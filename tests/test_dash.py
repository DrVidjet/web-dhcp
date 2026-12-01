#!/usr/bin/env python3
"""Тесты web-dhcp через HTTP: настоящий pxe-dash.py во временной папке, только stdlib.

    python3 tests/test_dash.py           # все тесты
    python3 tests/test_dash.py -v -k pin # подробно, только с «pin» в имени
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "pxe-dash.py")
HELPER = os.path.join(ROOT, "pxe-dhcp-fixed")
PRUNE = os.path.join(ROOT, "pxe-dash-prune")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Server:
    """pxe-dash.py в отдельном процессе; данные - во временной папке, настройки - из окружения."""

    def __init__(self, tmp, **conf):
        self.tmp = tmp
        self.port = conf.pop("port", None) or free_port()
        self.leases = os.path.join(tmp, "leases")
        self.hosts = os.path.join(tmp, "hosts")
        self.fixed = os.path.join(tmp, "fixed")
        self.labels = os.path.join(tmp, "labels")
        for d in (self.hosts, self.labels, self.fixed):
            os.makedirs(d, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("DASH_")}
        env.update(DASH_CONF=os.path.join(tmp, "нет.env"), DASH_BIND="127.0.0.1", DASH_PORT=str(self.port),
                   DASH_IFACE="lo", DASH_LEASES=self.leases, DASH_HOSTS_DIR=self.hosts,
                   DASH_LABELS_DIR=self.labels, DASH_FIXED_DIR=self.fixed, DASH_LOG_LEVEL="DEBUG",
                   DASH_ARP_FILE=os.path.join(tmp, "arp"))
        env.update({k: str(v) for k, v in conf.items()})
        self.proc = subprocess.Popen([sys.executable, "-I", APP], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def wait(self, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if self.proc.poll() is not None:
                raise RuntimeError("сервер завершился: " + self.proc.stdout.read().decode(errors="replace"))
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    return self
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("сервер не открыл порт %d" % self.port)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc.stdout.close()

    def add_lease(self, mac, ip, hostname="", expires_in=3600):
        with open(self.leases, "a", encoding="utf-8") as f:
            f.write("%d %s %s %s *\n" % (int(time.time()) + expires_in, mac, ip, hostname or "*"))

    def add_host(self, mac, ip="", vendor_class="", hostname="", last_seen=None):
        h = {"mac": mac, "first_seen": 1, "last_seen": int(last_seen or time.time()), "ip": ip}
        if vendor_class:
            h["vendor_class"] = vendor_class
        if hostname:
            h["hostname"] = hostname
        with open(os.path.join(self.hosts, mac.replace(":", "") + ".json"), "w", encoding="utf-8") as f:
            json.dump(h, f)


class Client:
    def __init__(self, port):
        self.base = "http://127.0.0.1:%d" % port

    def req(self, method, path, data=None, raw=False):
        h = {}
        if isinstance(data, (dict, list)):
            data = json.dumps(data).encode()
            h["Content-Type"] = "application/json"
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                code, body = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            code, body = e.code, e.read()
            e.close()
        if raw:
            return code, body
        try:
            return code, json.loads(body.decode() or "null")
        except ValueError:
            return code, body.decode(errors="replace")

    def get(self, path):
        return self.req("GET", path)

    def post(self, path, obj):
        return self.req("POST", path, obj)

    def rows(self):
        code, d = self.get("/api")
        assert code == 200, (code, d)
        return {r["mac"]: r for r in d}


class WebDhcpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="web-dhcp-test-")
        cls.srv = Server(cls.tmp)
        cls.srv.add_lease("aa:bb:cc:dd:ee:01", "10.0.0.5", "pc-one")
        cls.srv.add_lease("aa:bb:cc:dd:ee:02", "10.0.0.6")
        cls.srv.add_host("aa:bb:cc:dd:ee:01", "10.0.0.5", "PXEClient:Arch:00000", "pc-one")
        cls.srv.add_host("aa:bb:cc:dd:ee:02", "10.0.0.6", "", last_seen=int(time.time()) - 100 * 3600)
        cls.srv.wait()
        cls.c = Client(cls.srv.port)

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # ---------- просмотр ----------
    def test_api_rows(self):
        rows = self.c.rows()
        self.assertEqual(set(rows), {"aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"})
        r = rows["aa:bb:cc:dd:ee:01"]
        self.assertEqual((r["ip"], r["kind"], r["hostname"]), ("10.0.0.5", "PXE boot", "pc-one"))
        self.assertEqual(r["fixed_ip"], "")

    def test_page(self):
        code, body = self.c.req("GET", "/", raw=True)
        self.assertEqual(code, 200)
        text = body.decode()
        self.assertIn("<html", text.lower())
        self.assertIn('class="pin', text)
        self.assertIn("10.0.0.5", text)

    def test_404(self):
        self.assertEqual(self.c.req("GET", "/nope", raw=True)[0], 404)
        self.assertEqual(self.c.post("/api/nope", {})[0], 404)

    def test_label(self):
        self.assertEqual(self.c.post("/api/label", {"mac": "aa:bb:cc:dd:ee:01", "label": "  мой   комп  "})[0], 200)
        self.assertEqual(self.c.rows()["aa:bb:cc:dd:ee:01"]["label"], "мой комп")
        # XSS-текст хранится как текст, а не как HTML
        self.c.post("/api/label", {"mac": "aa:bb:cc:dd:ee:01", "label": "<script>x</script>"})
        code, body = self.c.req("GET", "/", raw=True)
        self.assertNotIn(b"<script>x</script>", body)
        self.assertIn(b"&lt;script&gt;x&lt;/script&gt;", body)
        self.c.post("/api/label", {"mac": "aa:bb:cc:dd:ee:01", "label": ""})

    # ---------- закрепление IP ----------
    def test_pin_custom_and_unpin(self):
        mac = "aa:bb:cc:dd:ee:02"
        code, d = self.c.post("/api/fix", {"mac": mac, "ip": "10.0.0.77"})
        self.assertEqual((code, d["ip"]), (200, "10.0.0.77"))
        self.assertEqual(self.c.rows()[mac]["fixed_ip"], "10.0.0.77")
        with open(os.path.join(self.srv.fixed, mac + ".json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["ip"], "10.0.0.77")
        self.assertEqual(self.c.post("/api/fix", {"mac": mac, "ip": ""})[0], 200)
        self.assertEqual(self.c.rows()[mac]["fixed_ip"], "")
        self.assertFalse(os.path.exists(os.path.join(self.srv.fixed, mac + ".json")))

    def test_pin_validation(self):
        mac = "aa:bb:cc:dd:ee:02"
        self.assertEqual(self.c.post("/api/fix", {"mac": mac, "ip": "999.1.1.1"})[0], 400)
        self.assertEqual(self.c.post("/api/fix", {"mac": "zz:bb:cc:dd:ee:02", "ip": "10.0.0.9"})[0], 400)
        self.assertEqual(self.c.post("/api/fix", {"mac": mac, "ip": "10.0.0.5"})[0], 400)  # аренда другого

    def test_pin_duplicate_ip(self):
        a, b = "aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"
        self.assertEqual(self.c.post("/api/fix", {"mac": a, "ip": "10.0.0.88"})[0], 200)
        self.assertEqual(self.c.post("/api/fix", {"mac": b, "ip": "10.0.0.88"})[0], 400)
        self.c.post("/api/fix", {"mac": a, "ip": ""})


class ArpTest(unittest.TestCase):
    """Клиенты, которых нет в арендах/истории, но они видны в ARP (статические адреса)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="web-dhcp-arp-")
        arp = os.path.join(cls.tmp, "arp")
        with open(arp, "w", encoding="utf-8") as f:
            f.write("IP address       HW type     Flags       HW address            Mask     Device\n")
            f.write("10.0.0.50 0x1 0x2 aa:bb:cc:dd:ee:50 * lo\n")
            f.write("10.0.0.51 0x1 0x0 aa:bb:cc:dd:ee:51 * lo\n")  # неполная запись - пропустить
        cls.srv = Server(cls.tmp, DASH_ARP_FILE=arp)
        # история со старым адресом: актуальный должен взяться из ARP
        cls.srv.add_host("aa:bb:cc:dd:ee:50", "10.0.0.40", hostname="static-pc")
        cls.srv.wait()
        cls.c = Client(cls.srv.port)

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_static_from_arp(self):
        rows = self.c.rows()
        self.assertIn("aa:bb:cc:dd:ee:50", rows)
        r = rows["aa:bb:cc:dd:ee:50"]
        self.assertEqual((r["ip"], r["online"], r["lease"], r["hostname"]),
                         ("10.0.0.50", True, "expired", "static-pc"))
        self.assertNotIn("aa:bb:cc:dd:ee:51", rows)

    def test_pin_static(self):
        mac = "aa:bb:cc:dd:ee:50"
        self.assertEqual(self.c.post("/api/fix", {"mac": mac, "ip": "10.0.0.250"})[0], 200)
        self.assertEqual(self.c.rows()[mac]["fixed_ip"], "10.0.0.250")
        self.assertEqual(self.c.post("/api/fix", {"mac": mac, "ip": ""})[0], 200)


class HelperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="web-dhcp-fixed-")
        self.fixed = os.path.join(self.tmp, "fixed")
        os.makedirs(self.fixed)
        self.hosts = os.path.join(self.tmp, "hosts")
        os.makedirs(self.hosts)
        self.arp = os.path.join(self.tmp, "arp")
        with open(self.arp, "w", encoding="utf-8") as f:
            f.write("IP address       HW type     Flags       HW address            Mask     Device\n")
        self.out = os.path.join(self.tmp, "fixed.hosts")
        with open(self.out, "w") as f:
            f.write("# old\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, mac, ip):
        with open(os.path.join(self.fixed, mac + ".json"), "w") as f:
            json.dump({"mac": mac, "ip": ip}, f)

    def put_arp(self, mac, ip):
        with open(self.arp, "a", encoding="utf-8") as f:
            f.write("%s 0x1 0x2 %s * lo\n" % (ip, mac))

    def run_helper(self, *args):
        if args and args[0] == "--dry-run":
            cmd = [sys.executable, "-I", HELPER, "--dry-run", self.fixed, self.out, self.hosts, self.arp, "lo"]
        else:
            cmd = [sys.executable, "-I", HELPER] + (list(args) or [self.fixed, self.out, self.hosts, self.arp, "lo"])
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)

    def test_generate(self):
        self.put("aa:bb:cc:dd:ee:03", "10.0.0.9")
        self.put("aa:bb:cc:dd:ee:04", "10.0.0.10")
        r = self.run_helper()
        self.assertEqual(r.returncode, 0, r.stdout)
        with open(self.out) as f:
            self.assertEqual(f.read(), "aa:bb:cc:dd:ee:03,10.0.0.9\naa:bb:cc:dd:ee:04,10.0.0.10\n")
        # удалили закрепление - строка пропала
        os.remove(os.path.join(self.fixed, "aa:bb:cc:dd:ee:03.json"))
        self.run_helper()
        with open(self.out) as f:
            self.assertEqual(f.read(), "aa:bb:cc:dd:ee:04,10.0.0.10\n")

    def test_bad_json_skipped(self):
        with open(os.path.join(self.fixed, "aa:bb:cc:dd:ee:05.json"), "w") as f:
            f.write("{ битый")
        self.put("aa:bb:cc:dd:ee:06", "10.0.0.11")
        r = self.run_helper()
        self.assertEqual(r.returncode, 0, r.stdout)
        with open(self.out) as f:
            self.assertEqual(f.read(), "aa:bb:cc:dd:ee:06,10.0.0.11\n")

    def test_dry_run(self):
        self.put("aa:bb:cc:dd:ee:07", "10.0.0.12")
        r = self.run_helper("--dry-run")
        self.assertIn(b"aa:bb:cc:dd:ee:07,10.0.0.12", r.stdout)
        with open(self.out) as f:
            self.assertEqual(f.read(), "# old\n")

    def test_arp_import(self):
        self.put_arp("aa:bb:cc:dd:ee:60", "10.0.0.60")
        r = self.run_helper()
        self.assertEqual(r.returncode, 0, r.stdout)
        path = os.path.join(self.hosts, "aabbccddee60.json")
        with open(path) as f:
            h = json.load(f)
        self.assertEqual((h["mac"], h["ip"], h["last_action"]), ("aa:bb:cc:dd:ee:60", "10.0.0.60", "arp"))
        self.assertGreater(h["last_seen"], 0)
        # адрес изменился (статический клиент переехал) - история обновилась
        os.remove(self.arp)
        with open(self.arp, "w", encoding="utf-8") as f:
            f.write("IP address       HW type     Flags       HW address            Mask     Device\n")
        self.put_arp("aa:bb:cc:dd:ee:60", "10.0.0.61")
        self.run_helper()
        with open(path) as f:
            self.assertEqual(json.load(f)["ip"], "10.0.0.61")

    def test_arp_does_not_touch_dhcp(self):
        path = os.path.join(self.hosts, "aabbccddee61.json")
        with open(path, "w") as f:
            json.dump({"mac": "aa:bb:cc:dd:ee:61", "ip": "10.0.0.5", "last_action": "add",
                       "first_seen": 1, "last_seen": 1}, f)
        self.put_arp("aa:bb:cc:dd:ee:61", "10.0.0.62")
        self.run_helper()
        with open(path) as f:
            h = json.load(f)
        self.assertEqual((h["ip"], h["last_action"]), ("10.0.0.5", "add"))


class PruneTest(unittest.TestCase):
    def test_pinned_not_forgotten(self):
        tmp = tempfile.mkdtemp(prefix="web-dhcp-prune-")
        try:
            hosts = os.path.join(tmp, "hosts")
            fixed = os.path.join(tmp, "fixed")
            os.makedirs(hosts)
            os.makedirs(fixed)
            old = int(time.time()) - 100 * 3600
            for mac in ("aa:bb:cc:dd:ee:10", "aa:bb:cc:dd:ee:11"):
                with open(os.path.join(hosts, mac.replace(":", "") + ".json"), "w") as f:
                    json.dump({"mac": mac, "ip": "10.0.0.20", "last_seen": old, "first_seen": 1}, f)
            with open(os.path.join(fixed, "aa:bb:cc:dd:ee:11.json"), "w") as f:
                json.dump({"mac": "aa:bb:cc:dd:ee:11", "ip": "10.0.0.21"}, f)
            env = dict(os.environ, DASH_HOSTS_DIR=hosts, DASH_FIXED_DIR=fixed, DASH_PRUNE_HOURS="24",
                       DASH_ARP_FILE=os.path.join(tmp, "нет.arp"), DASH_LOG_LEVEL="DEBUG")
            r = subprocess.run([sys.executable, "-I", PRUNE], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=30)
            self.assertEqual(r.returncode, 0, r.stdout)
            self.assertFalse(os.path.exists(os.path.join(hosts, "aabbccddee10.json")))
            self.assertTrue(os.path.exists(os.path.join(hosts, "aabbccddee11.json")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
