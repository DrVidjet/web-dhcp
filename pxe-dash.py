#!/usr/bin/env python3
"""web-dhcp (pxe-dash): веб-страница с клиентами DHCP-сети (аренды dnsmasq).

Показывает аренды dnsmasq, находит BMC/IPMI (IPMI ping на UDP 623), PXE-клиентов (vendor class PXEClient),
кто сейчас в сети (ARP), производителя по MAC, подписи; при желании - статус iVentoy.
Только stdlib python3 (>= 3.7). Настройки - .env рядом со скриптом (пишет start.sh, все ключи - в .env.example) или DASH_*.
Можно закрепить IP за клиентом (MAC): оставить текущий или вписать свой - пишет dhcp-host файл в DASH_FIXED_DIR,
его подключает dnsmasq (dhcp-hostsdir, ставит start.sh); после рестарта dnsmasq клиент получит закреплённый адрес.
"""
import html
import ipaddress
import json
import logging
import os
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def load_conf():
    """.env (KEY=VALUE, # - комментарий) рядом со скриптом (старое имя - config.env);
    переменные окружения DASH_* важнее. Пустое значение = не задано."""
    conf = {}
    here = os.path.dirname(os.path.realpath(__file__))
    for path in ([os.environ["DASH_CONF"]] if os.environ.get("DASH_CONF") else
                 [os.path.join(here, ".env"), os.path.join(here, "config.env")]):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        if v.strip():
                            conf[k.strip()] = v.strip()
            break
        except OSError:
            continue
    conf.update((k, v) for k, v in os.environ.items() if k.startswith("DASH_"))
    return conf


def setup_logging(level):
    """Уровень: ERROR / WARNING / INFO / DEBUG. Вывод - stderr (systemd пишет его в файл лога или журнал);
    в журнал - без времени, его journald ставит сам."""
    lvl = logging.getLevelName(str(level).strip().upper())
    fmt = "%(levelname)s %(message)s" if os.environ.get("JOURNAL_STREAM") else "%(asctime)s %(levelname)s %(message)s"
    logging.basicConfig(level=lvl if isinstance(lvl, int) else logging.INFO, format=fmt, datefmt="%Y-%m-%d %H:%M:%S")
    if not isinstance(lvl, int):
        logging.warning("DASH_LOG_LEVEL=%s - нет такого уровня (ERROR/WARNING/INFO/DEBUG), взят INFO", level)


C = load_conf()
setup_logging(C.get("DASH_LOG_LEVEL", "INFO"))
log = logging.getLogger("pxe-dash")
_warned = set()


def warn_once(key, msg, *args):
    """Предупреждение один раз на ключ (иначе - при каждом обновлении страницы)."""
    if key not in _warned:
        _warned.add(key)
        log.warning(msg, *args)


LISTEN = (C.get("DASH_BIND", "0.0.0.0"), int(C.get("DASH_PORT", "8080")))
IFACE = C.get("DASH_IFACE", "")                      # интерфейс DHCP-сети: по его ARP-таблице - «в сети»
LEASES = C.get("DASH_LEASES", "/var/lib/misc/dnsmasq.leases")
ARP_FILE = C.get("DASH_ARP_FILE", "/proc/net/arp")   # кто сейчас в сети (в т.ч. статические адреса)
HOSTS_DIR = C.get("DASH_HOSTS_DIR", "/var/lib/web-dhcp/hosts")  # пишет pxe-dhcp-hook
TITLE = C.get("DASH_TITLE", "DHCP-клиенты")
SERVER_ADDR = C.get("DASH_SERVER_ADDR", "")          # показывается в шапке
IPMI_URL = C.get("DASH_IPMI_URL", "")                # ссылка «IPMI сервера» в шапке (пусто - нет)
IVENTOY_PORT = C.get("DASH_IVENTOY_PORT", "")        # порт iVentoy на этом сервере (пусто - блок iVentoy не показывать)
IVENTOY_API = "http://127.0.0.1:%s/iventoy/json" % IVENTOY_PORT
SHARE_URL = C.get("DASH_SHARE_URL", "")              # ссылка «Общая папка»; {host} - адрес, по которому открыта страница
SMB_PATH = C.get("DASH_SMB_PATH", "")                # путь Samba-шары для показа рядом со ссылкой
PROBE_INTERVAL = int(C.get("DASH_PROBE_INTERVAL", "60"))
# подписи строк (MAC -> текст); каталог создаёт systemd (StateDirectory=...)
LABELS = os.path.join(C.get("DASH_LABELS_DIR") or os.environ.get("STATE_DIRECTORY", "/var/lib/web-dhcp-labels"),
                      "labels.json")
labels_lock = threading.Lock()
# закреплённые IP (MAC -> адрес): JSON рядом с подписями (StateDirectory), из него pxe-dhcp-fixed собирает
# dhcp-hostsfile dnsmasq; пусто - вычислить от папки подписей
FIXED_DIR = C.get("DASH_FIXED_DIR", "") or os.path.join(os.path.dirname(LABELS), "fixed")
fixed_lock = threading.Lock()

def read_fixed():
    """MAC -> закреплённый IP (из имени файла <mac>.json и его содержимого {"ip": "..."})."""
    out = {}
    if not FIXED_DIR:
        return out
    try:
        names = os.listdir(FIXED_DIR)
    except OSError:
        return out
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(FIXED_DIR, n), encoding="utf-8") as f:
                d = json.load(f)
            out[n[:-5].lower()] = str(d.get("ip", ""))
        except (OSError, ValueError) as ex:
            warn_once("fixed:" + n, "закрепление %s не прочитано: %s", os.path.join(FIXED_DIR, n), ex)
    return out


def check_ip_free(mac, ip):
    """Адрес уже закреплён за другим клиентом или выдан dnsmasq?"""
    for m, fip in read_fixed().items():
        if fip == ip and m != mac:
            raise ValueError("этот IP уже закреплён за %s" % m)
    leases = read_leases()
    taken = {lease["ip"]: m for m, lease in leases.items()}
    holder = taken.get(ip)
    if holder and holder != mac:
        raise ValueError("этот IP сейчас в аренде у %s" % holder)


def set_fixed(mac, ip):
    """Закрепить IP за MAC (ip="" - убрать закрепление): пишет <MAC>.json рядом с подписями."""
    mac = mac.lower().strip()
    if len(mac) != 17 or any(c not in "0123456789abcdef:" for c in mac):
        raise ValueError("bad mac")
    ip = str(ip).strip()
    if ip:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            raise ValueError("плохой адрес: %r" % ip)
        if a.version != 4:
            raise ValueError("нужен IPv4")
        check_ip_free(mac, ip)
    with fixed_lock:
        os.makedirs(FIXED_DIR, exist_ok=True)
        path = os.path.join(FIXED_DIR, mac + ".json")
        if ip:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"mac": mac, "ip": ip}, f)
            os.replace(tmp, path)
        else:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
    return ip


def read_labels():
    try:
        with open(LABELS) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as ex:
        warn_once("labels", "подписи не прочитать (%s): %s", LABELS, ex)
        return {}


def set_label(mac, text):
    mac = mac.lower().strip()
    if len(mac) != 17 or any(c not in "0123456789abcdef:" for c in mac):
        raise ValueError("bad mac")
    text = " ".join(str(text).split())[:100]
    with labels_lock:
        d = read_labels()
        old = d.get(mac, "")
        if text:
            d[mac] = text
        else:
            d.pop(mac, None)
        tmp = LABELS + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, LABELS)
    if text != old:
        return old

# IPMI v1.5 Get Channel Authentication Capabilities (what "ipmitool ping" style tools send)
IPMI_PROBE = bytes.fromhex("0600ff07000000000000000000092018c88100388e04b5")

OUI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "oui.tsv")  # IEEE OUI: "XXXXXX<TAB>name"
# короткие имена для частых производителей (по началу официального названия)
SHORT = (("super micro", "Supermicro"), ("giga-byte", "Gigabyte"), ("dell", "Dell"),
         ("hewlett packard", "HPE"), ("inspur", "Inspur"), ("asustek", "ASUS"),
         ("micro-star", "MSI"), ("asrock", "ASRock"), ("intel", "Intel"), ("lenovo", "Lenovo"),
         ("huawei", "Huawei"), ("realtek", "Realtek"), ("broadcom", "Broadcom"),
         ("mellanox", "Mellanox"), ("tyan", "Tyan"), ("fujitsu", "Fujitsu"), ("cisco", "Cisco"))


def load_oui():
    oui = {}
    try:
        with open(OUI_FILE, encoding="utf-8", errors="replace") as f:
            for line in f:
                k, _, name = line.rstrip("\n").partition("\t")
                low = name.lower()
                oui[k.lower()] = next((v for p, v in SHORT if low.startswith(p)), name.strip())
    except OSError as ex:
        log.warning("база производителей не прочитана (%s): %s", OUI_FILE, ex)
    return oui


OUI = load_oui()

ipmi_cache = {}  # ip -> (is_bmc, checked_at)
iv_state = {"ok": None}  # iVentoy отвечал ли в прошлый раз - пишем в лог только перемены
lock = threading.Lock()


def probe_ipmi(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1.0)
    try:
        for _ in range(2):
            s.sendto(IPMI_PROBE, (ip, 623))
            try:
                data, _addr = s.recvfrom(512)
                if data[:4] == b"\x06\x00\xff\x07":
                    return True
            except socket.timeout:
                continue
        return False
    except OSError:
        return False
    finally:
        s.close()


def read_leases():
    leases = {}
    try:
        with open(LEASES) as f:
            for line in f:
                p = line.split()
                # a client can hold several leases: keep the newest one
                if len(p) >= 4:
                    try:
                        exp = int(p[0])
                    except ValueError:
                        continue  # dnsmasq дописывает комментарии/мусор при сбое - пропускаем
                    if exp > leases.get(p[1].lower(), {}).get("expires", 0):
                        leases[p[1].lower()] = {"expires": exp, "ip": p[2],
                                                "hostname": "" if p[3] == "*" else p[3]}
    except FileNotFoundError:
        pass
    return leases


def read_hosts():
    hosts = {}
    try:
        names = os.listdir(HOSTS_DIR)
    except FileNotFoundError:
        return hosts
    for n in names:
        if not n.endswith(".json"):
            continue
        try:
            with open(os.path.join(HOSTS_DIR, n)) as f:
                h = json.load(f)
            hosts[h["mac"].lower()] = h
        except Exception as ex:
            warn_once("host:" + n, "история клиента %s не прочитана: %s", os.path.join(HOSTS_DIR, n), ex)
            continue
    return hosts


def read_arp():
    arp = {}
    try:
        with open(ARP_FILE) as f:
            next(f)
            for line in f:
                p = line.split()
                if len(p) >= 6 and (not IFACE or p[5] == IFACE) and p[2] == "0x2":
                    arp[p[0]] = p[3].lower()
    except OSError:
        pass
    return arp


def iventoy_status():
    out, err = {}, None
    for m in ("query_status", "get_dhcp_mode"):
        try:
            req = urllib.request.Request(IVENTOY_API, data=json.dumps({"method": m}).encode(),
                                         headers={"Content-Type": "application/json"})
            out.update(json.load(urllib.request.urlopen(req, timeout=2)))
        except Exception as ex:
            err = ex
    if (err is None) != iv_state["ok"]:
        if err is None:
            log.info("iVentoy (%s) отвечает", IVENTOY_API)
        else:
            log.warning("iVentoy (%s) не отвечает: %s", IVENTOY_API, err)
        iv_state["ok"] = err is None
    return out


def collect():
    leases, hosts, arp, labels = read_leases(), read_hosts(), read_arp(), read_labels()
    fixed = read_fixed()
    arp_by_mac = {}
    for aip, amac in arp.items():
        arp_by_mac.setdefault(amac, aip)  # MAC -> адрес из ARP (в т.ч. статический, без аренды)
    now = int(time.time())
    rows = []
    for mac in set(leases) | set(hosts) | set(fixed) | set(arp_by_mac):
        lease, host = leases.get(mac, {}), hosts.get(mac, {})
        live = bool(lease and lease["expires"] > now)
        ip = (lease.get("ip") if live else "") or arp_by_mac.get(mac) or host.get("ip") or fixed.get(mac, "")
        if not ip:
            continue
        vc = host.get("vendor_class", "")
        with lock:
            is_bmc = ipmi_cache.get(ip, (False, 0))[0]
        if is_bmc:
            kind = "BMC / IPMI"
        elif vc.startswith("PXEClient"):
            kind = "PXE boot"
        else:
            kind = "OS"  # DHCP-клиент без PXEClient (PXE-загрузчик всегда его шлёт)
        rows.append({
            "mac": mac, "label": labels.get(mac, ""), "ip": ip, "kind": kind, "vendor_class": vc,
            "fixed_ip": fixed.get(mac, ""),
            "hostname": lease.get("hostname") or host.get("hostname") or host.get("supplied_hostname", ""),
            "vendor": OUI.get(mac.replace(":", "")[:6], ""),
            "online": arp_by_mac.get(mac) == ip,
            "lease": "active" if live else "expired",
            "expires": lease.get("expires", 0), "last_seen": host.get("last_seen", 0),
            "first_seen": host.get("first_seen", 0),
        })
    rows.sort(key=lambda r: (r["kind"] != "BMC / IPMI", r["lease"] != "active", ip_key(r["ip"])))
    return rows


def prober():
    while True:
        ips = {r["ip"] for r in collect() if r["ip"] and (r["online"] or r["lease"] == "active")}
        try:
            for ip in ips:
                res = probe_ipmi(ip)
                with lock:
                    was = ipmi_cache.get(ip, (None, 0))[0]
                    ipmi_cache[ip] = (res, time.time())
                if res and not was:
                    log.info("BMC/IPMI: %s отвечает на UDP 623", ip)
                elif was and not res:
                    log.info("BMC/IPMI: %s перестал отвечать на UDP 623", ip)
            log.debug("опрос IPMI: адресов %d, BMC %d", len(ips),
                      sum(1 for ip in ips if ipmi_cache.get(ip, (False,))[0]))
        except Exception:
            log.exception("опрос IPMI")
        time.sleep(PROBE_INTERVAL)


def fmt_time(ts):
    return time.strftime("%d.%m %H:%M:%S", time.localtime(ts)) if ts else ""


def ip_key(ip):
    """Ключ сортировки адреса; нечисловой/пустой адрес - в конец."""
    try:
        return tuple(int(x) for x in ip.split("."))
    except ValueError:
        return ()


def numstr(t):
    return str(t) if t else ""


PAGE = r"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%%title%%</title>
<style>
:root{--bg:#f4f6fb;--card:#fff;--fg:#1f2430;--muted:#6b7280;--line:#e6e9f0;--accent:#4f46e5;--accent2:#6366f1;--ok:#16a34a;--warn:#d97706;--off:#9ca3af;--bmc:#fff7e6;--shadow:0 1px 2px rgba(16,24,40,.06),0 8px 24px rgba(16,24,40,.06)}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--fg:#e6e8ee;--muted:#9aa3b2;--line:#262b36;--accent:#a5b4fc;--accent2:#818cf8;--bmc:#2a2214;--off:#6b7280;--shadow:0 1px 2px rgba(0,0,0,.4),0 8px 24px rgba(0,0,0,.35)}}
a{color:var(--accent)}
a:hover{color:var(--accent2)}
.chip a{color:var(--accent);text-decoration:none;font-weight:600}
.chip a:hover{text-decoration:underline}
*{box-sizing:border-box}
body{margin:0;padding:28px 18px 60px;color:var(--fg);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background-color:var(--bg);background-image:radial-gradient(1100px 620px at 8% -12%,rgba(99,102,241,.10),transparent 70%),radial-gradient(900px 520px at 100% -5%,rgba(56,189,248,.05),transparent 72%);background-repeat:no-repeat;background-attachment:fixed;min-height:100vh}
@media (prefers-color-scheme:dark){body{background-image:radial-gradient(1100px 620px at 8% -12%,rgba(99,102,241,.16),transparent 70%),radial-gradient(900px 520px at 100% -5%,rgba(56,189,248,.07),transparent 72%)}}
.wrap{max-width:1500px;margin:0 auto}
.head{display:flex;flex-wrap:wrap;gap:10px 22px;align-items:flex-end;justify-content:space-between;margin-bottom:6px}
h1{font-size:24px;letter-spacing:-.02em;margin:0}
.srv{color:var(--muted);font-size:14px;display:flex;flex-wrap:wrap;gap:4px 16px}
.srv b{color:var(--fg)} .srv a{color:var(--accent);text-decoration:none} .srv a:hover{text-decoration:underline}
.sub{color:var(--muted);font-size:13px;margin:2px 0 18px}
.cards{display:flex;flex-wrap:wrap;gap:12px;margin-bottom:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 18px;box-shadow:var(--shadow)}
.stat{min-width:118px} .stat .n{font-size:26px;font-weight:700;letter-spacing:-.03em} .stat .t{font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}
.chip{display:inline-flex;gap:8px;align-items:center;font-size:14px}
table{width:100%;border-collapse:separate;border-spacing:0;font-size:14px}
thead th{position:sticky;top:0;z-index:1;background:var(--card);border-bottom:1px solid var(--line);padding:11px 12px;text-align:left;font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);white-space:nowrap}
th.s{cursor:pointer;user-select:none} th.s:hover{color:var(--accent)}
th.s[data-dir="1"]::after{content:" ▲"} th.s[data-dir="-1"]::after{content:" ▼"}
tbody td{padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:middle}
tbody tr:hover td{background:rgba(99,102,241,.05)}
tbody tr:last-child td{border-bottom:none}
tr.bmc td{background:var(--bmc)} tr.bmc:hover td{background:var(--bmc)}
.lbl{cursor:pointer;font-weight:600;min-width:90px;border-radius:8px} .lbl:hover{outline:2px dashed var(--accent2);outline-offset:-2px}
.lbl:empty::after{content:"✎";color:var(--off);font-weight:400}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px}
.ip{display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.ip a{color:var(--accent);text-decoration:none;font-weight:600}
.badge{display:inline-flex;align-items:center;gap:5px;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;white-space:nowrap}
.b-os{background:rgba(107,114,128,.14);color:var(--muted)}
.b-pxe{background:rgba(79,70,229,.14);color:var(--accent2)}
.b-bmc{background:rgba(217,119,6,.16);color:var(--warn)}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block}
.dot.on{background:var(--ok);box-shadow:0 0 0 3px rgba(22,163,74,.18)} .dot.off{background:var(--off)}
.on-t{color:var(--ok);font-weight:600} .off-t{color:var(--off)}
.exp{color:var(--off)}
.pin{border:1px solid var(--line);background:transparent;color:var(--off);border-radius:8px;cursor:pointer;font-size:13px;line-height:1;padding:4px 6px;margin-left:2px;transition:.15s}
.pin:hover{border-color:var(--accent);color:var(--accent)}
.pin.set{color:var(--warn);border-color:rgba(217,119,6,.4);background:rgba(217,119,6,.1)}
.fixed{font-size:11px;color:var(--warn);font-weight:600;white-space:nowrap}
.flt{display:flex;flex-wrap:wrap;gap:12px;align-items:center;margin:0 0 12px;font-size:14px}
.flt label{display:inline-flex;gap:7px;align-items:center;cursor:pointer;user-select:none}
.flt input[type=search]{flex:1;min-width:220px;max-width:380px;padding:8px 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--fg);font:inherit}
.flt input[type=search]:focus{outline:2px solid var(--accent2);outline-offset:1px}
.cnt{color:var(--muted)} .hint{color:var(--muted);font-size:12px}
.tblcard{background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);overflow:auto;max-height:calc(100vh - 340px)}
</style></head><body><div class="wrap">
<div class="head"><h1>%%title%%</h1><div class="srv">%%srv%%</div></div>
<div class="sub">Обновляется каждые 15 секунд · IPMI (UDP 623) проверяется раз в минуту · 📌 рядом с IP — закрепить текущий адрес или вписать свой</div>
<div class="cards">%%boxes%%
<div class="card stat"><div class="n">%%active%%</div><div class="t">активных аренд</div></div>
<div class="card stat"><div class="n">%%bmcs%%</div><div class="t">BMC / IPMI</div></div>
<div class="card stat"><div class="n">%%pins%%</div><div class="t">закреплено IP</div></div>
</div>
<div class="flt"><input type="search" id="q" placeholder="Поиск: имя, IP, MAC, hostname, производитель…">
<label><input type="checkbox" id="onlyon"> Только те, что в сети</label>
<span class="cnt" id="cnt"></span></div>
<div class="tblcard"><table id="t"><thead><tr><th class="s" title="Щелчок по ячейке — изменить подпись">Имя</th><th class="s">Тип</th><th class="s">IP</th><th class="s">MAC</th><th class="s">Производитель</th><th class="s">Hostname</th><th class="s">Vendor class</th><th class="s">В сети</th><th class="s">Аренда до</th><th class="s">Последний запрос</th><th class="s">Впервые</th></tr></thead>
<tbody>%%rows%%</tbody></table></div>
<script>
let editing=false;
async function api(path,obj){
  const r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(obj)});
  if(!r.ok){let m="HTTP "+r.status;try{m=(await r.json()).error||m}catch(e){}throw new Error(m)}
  return r.json();
}
document.querySelectorAll("td.lbl").forEach(td=>td.onclick=async()=>{
  editing=true;
  const v=prompt("Подпись для "+td.dataset.mac+" (пусто — убрать):",td.textContent);
  if(v!==null){try{await api("/api/label",{mac:td.dataset.mac,label:v});td.textContent=v.trim().replace(/\s+/g," ")}catch(e){alert("Не сохранилось: "+e.message)}}
  editing=false;
});
document.querySelectorAll("button.pin").forEach(b=>b.onclick=async()=>{
  editing=true;
  const cur=b.dataset.fixed||b.dataset.ip||"";
  const v=prompt("Закрепить IP за "+b.dataset.mac+"\nEnter — текущий"+(cur?" "+cur:"")+", пусто — снять закрепление, или впишите свой:",cur);
  if(v!==null){try{await api("/api/fix",{mac:b.dataset.mac,ip:v.trim()});location.reload()}catch(e){alert("Не сохранено: "+e.message);editing=false}}
  else editing=false;
});
const tb=document.querySelector("#t tbody"),ths=[...document.querySelectorAll("#t th.s")];
const orig=[...tb.rows],q=document.getElementById("q");
const st=JSON.parse(localStorage.getItem("pxeView")||"{}");
if(st.onlyOn===undefined)st.onlyOn=true;
const coll=new Intl.Collator("ru",{numeric:true,sensitivity:"base"});
const key=(tr,i)=>{const c=tr.cells[i];return c?(c.dataset.v!==undefined?c.dataset.v:c.textContent.trim()):""};
function render(){
  localStorage.setItem("pxeView",JSON.stringify(st));
  ths.forEach((th,i)=>th.dataset.dir=i===st.col?st.dir:"");
  let rows=orig.slice();
  if(st.col!==undefined&&st.dir)rows.sort((a,b)=>{
    const x=key(a,st.col),y=key(b,st.col);
    if(x===""||y==="")return(x==="")-(y==="");
    const nx=Number(x),ny=Number(y);
    const r=(!isNaN(nx)&&!isNaN(ny))?nx-ny:coll.compare(x,y);
    return r*st.dir;
  });
  const needle=(q.value||"").trim().toLowerCase();
  let shown=0;
  rows.forEach(tr=>{
    const hide=(st.onlyOn&&tr.dataset.on==="0")||(needle!==""&&!(tr.dataset.search||"").includes(needle));
    tr.style.display=hide?"none":"";
    if(!hide&&tr.dataset.on!==undefined)shown++;
    tb.appendChild(tr);
  });
  const total=orig.filter(tr=>tr.dataset.on!==undefined).length;
  document.getElementById("cnt").textContent="показано "+shown+" из "+total;
}
ths.forEach((th,i)=>th.onclick=()=>{
  if(st.col!==i){st.col=i;st.dir=1}
  else if(st.dir===1)st.dir=-1;
  else{delete st.col;delete st.dir}
  render();
});
const cb=document.getElementById("onlyon");cb.checked=st.onlyOn;
cb.onchange=()=>{st.onlyOn=cb.checked;render()};
q.oninput=render;
render();
setInterval(()=>{if(!editing)location.reload()},15000);
</script></div></body></html>"""

DHCP_MODES = {0: "Internal", 1: "External", 2: "ExternalNet", 3: "Proxy", 4: "ProxyNet"}


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # обрыв соединения клиентом - не ошибка
        ex = sys.exc_info()[1]
        if isinstance(ex, (ConnectionResetError, BrokenPipeError, TimeoutError)):
            log.debug("%s: соединение оборвано: %s", client_address[0], ex)
        else:
            log.exception("%s: ошибка при обработке запроса", client_address[0])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        log.debug("%s %s", self.client_address[0], fmt % a)

    def do_POST(self):
        if self.path not in ("/api/label", "/api/fix"):
            self.send_error(404)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4096:
                raise ValueError("too big")
            d = json.loads(self.rfile.read(n) or b"{}")
            if self.path == "/api/label":
                old = set_label(d.get("mac", ""), d.get("label", ""))
                if old is not None:
                    log.info("%s: подпись %s: «%s» -> «%s»", self.client_address[0], str(d.get("mac", "")).lower().strip(),
                             old, " ".join(str(d.get("label", "")).split())[:100])
                code, body = 200, b'{"ok": true}'
            else:
                ip = set_fixed(d.get("mac", ""), d.get("ip", ""))
                log.info("%s: закрепление %s: %s", self.client_address[0], str(d.get("mac", "")).lower().strip(),
                         "«%s»" % ip if ip else "убрано")
                code, body = 200, json.dumps({"ok": True, "ip": ip}).encode()
        except Exception as ex:
            log.warning("%s: %s: %s", self.client_address[0], self.path, ex)
            code, body = 400, json.dumps({"error": str(ex)}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path not in ("/api", "/", "/index.html"):
            self.send_error(404)
            return
        rows = collect()
        if self.path == "/api":
            body = json.dumps(rows, ensure_ascii=False).encode()
            ctype = "application/json"
        else:
            iv = iventoy_status() if IVENTOY_PORT else {}
            e = html.escape
            trs = []
            for r in rows:
                ip = e(r["ip"])
                if r["kind"] == "BMC / IPMI" and r["ip"]:
                    ip = '<a href="https://%s/" target="_blank" rel="noopener">%s</a>' % (ip, ip)
                try:
                    ipv = "".join("%03d" % int(x) for x in r["ip"].split(".")) if r["ip"] else ""
                except ValueError:
                    ipv = ""
                fx = r["fixed_ip"]
                fixed = (' <span class="fixed" title="статическая аренда dnsmasq">%s</span>' % e(fx)) if fx else ""
                pin_cls = " set" if fx else ""
                pin_title = e("Закреплён: %s — изменить или снять" % fx if fx else "Закрепить IP: текущий или свой")
                badge = {"BMC / IPMI": "b-bmc", "PXE boot": "b-pxe"}.get(r["kind"], "b-os")
                online = r["online"]
                search = " ".join((r["label"], r["kind"], r["ip"], r["mac"], r["vendor"], r["hostname"],
                                   r["vendor_class"])).lower()
                trs.append(
                    '<tr class="%s" data-on="%d" data-search="%s">'
                    '<td class="lbl" data-mac="%s">%s</td><td><span class="badge %s">%s</span></td>'
                    '<td data-v="%s"><span class="ip">%s%s<button class="pin%s" data-mac="%s" data-ip="%s" '
                    'data-fixed="%s" title="%s">📌</button></span></td><td><code>%s</code></td>'
                    '<td>%s</td><td>%s</td><td>%s</td>'
                    '<td class="%s" data-v="%d"><span class="dot %s"></span> %s</td>'
                    '<td class="%s" data-v="%s">%s</td><td data-v="%s">%s</td><td data-v="%s">%s</td></tr>' % (
                        "bmc" if r["kind"] == "BMC / IPMI" else "", 1 if online else 0, e(search),
                        e(r["mac"]), e(r["label"]), badge, e(r["kind"]), ipv, ip, fixed, pin_cls,
                        e(r["mac"]), e(r["ip"]), e(fx), pin_title, e(r["mac"]),
                        e(r["vendor"]), e(r["hostname"]), e(r["vendor_class"]),
                        "on-t" if online else "off-t", 1 if online else 0, "on" if online else "off",
                        "да" if online else "нет",
                        "" if r["lease"] == "active" else "exp", numstr(r["expires"]), fmt_time(r["expires"]),
                        numstr(r["last_seen"]), fmt_time(r["last_seen"]), numstr(r["first_seen"]), fmt_time(r["first_seen"])))
            host = self.headers.get("Host", "").rsplit(":", 1)[0].strip("[]") or SERVER_ADDR or "127.0.0.1"
            srv = []
            if SERVER_ADDR:
                srv.append("Сервер: <b>%s</b>" % e(SERVER_ADDR))
            if IPMI_URL:
                ipmi_name = urllib.parse.urlsplit(IPMI_URL).hostname or IPMI_URL
                srv.append('IPMI сервера: <a href="%s" target="_blank" rel="noopener"><b>%s</b></a>' % (e(IPMI_URL), e(ipmi_name)))
            boxes = ""
            if IVENTOY_PORT:
                boxes += ('<div class="card chip">iVentoy: <b>%s</b> · режим DHCP: <b>%s</b> · '
                          '<a href="http://%s:%s/" target="_blank" rel="noopener">веб-интерфейс</a></div>\n') % (
                    e(str(iv.get("status", "нет ответа"))), DHCP_MODES.get(iv.get("dhcp_mode"), "?"), e(host), e(IVENTOY_PORT))
            if SHARE_URL or SMB_PATH:
                boxes += '<div class="card chip">%s%s</div>\n' % (
                    '<a href="%s" target="_blank" rel="noopener">Общая папка</a>' % e(SHARE_URL.replace("{host}", host)) if SHARE_URL else "Общая папка",
                    ": <code>%s</code>" % e(SMB_PATH) if SMB_PATH else "")
            body = (PAGE.replace("%%title%%", e(TITLE))
                    .replace("%%srv%%", " · ".join(srv))
                    .replace("%%boxes%%", boxes)
                    .replace("%%active%%", str(sum(r["lease"] == "active" for r in rows)))
                    .replace("%%bmcs%%", str(sum(r["kind"] == "BMC / IPMI" for r in rows)))
                    .replace("%%pins%%", str(sum(1 for r in rows if r["fixed_ip"])))
                    .replace("%%rows%%", "\n".join(trs) or '<tr><td colspan="11" class="cnt">Пока нет ни одной аренды</td></tr>')
                    ).encode()
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    log.info("запуск: %s:%d, интерфейс %s, аренды %s, история %s, закрепления %s, уровень лога %s", LISTEN[0], LISTEN[1],
             IFACE or "все", LEASES, HOSTS_DIR, FIXED_DIR or "выключены",
             logging.getLevelName(logging.getLogger().level))
    threading.Thread(target=prober, daemon=True).start()
    Server(LISTEN, Handler).serve_forever()
