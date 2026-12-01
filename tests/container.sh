#!/usr/bin/env bash
# Проверка start.sh в контейнере без systemd (CI гоняет её на Debian 10/12/13 и Ubuntu):
# ставит пакеты, venv, .env, unit-файлы, logrotate, конфиг dnsmasq; запускает программу вручную
# и проверяет HTTP, закрепление IP, хелпер dhcp-hostsfile и --uninstall.
#   docker run --rm -v "$PWD:/src:ro" debian:12 bash /src/tests/container.sh
set -uo pipefail

SRC=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)
pass=0 fail=0
ok() { echo "  ok    $1"; pass=$((pass + 1)); }
bad() { echo "  FAIL  $1"; [ -n "${2:-}" ] && echo "        $2"; fail=$((fail + 1)); }
check() { local n=$1; shift; if "$@" >/dev/null 2>&1; then ok "$n"; else bad "$n" "$*"; fi; }

A=$(mktemp)
cat >"$A" <<'EOF'
INSTALL_DIR=/opt/web-dhcp
DASH_PORT=18080
INSTALL_DHCP=y
DASH_PRUNE_HOURS=24
INSTALL_LOG_DIR=/opt/web-dhcp/log
EOF

echo "== start.sh -y"
if bash "$SRC/start.sh" -y --answers "$A"; then ok "start.sh отработал"; else bad "start.sh отработал"; fi
echo "== повторный запуск (обновление)"
if bash "$SRC/start.sh" -y; then ok "повторный start.sh"; else bad "повторный start.sh"; fi

D=/opt/web-dhcp
check "venv" "$D/venv/bin/python3" -c 'import sys; assert sys.version_info >= (3, 7)'
for f in pxe-dash.py pxe-dhcp-hook pxe-dash-prune pxe-dhcp-fixed; do
  check "$f: shebang на venv" grep -q "^#!$D/venv/bin/python3 -I" "$D/$f"
done
check ".env: порт" grep -qx 'DASH_PORT=18080' "$D/.env"
check ".env: служба" grep -qx 'INSTALL_SERVICE=web-dhcp' "$D/.env"
check "unit панели" grep -q "ExecStart=$D/venv/bin/python3 -I $D/pxe-dash.py" /etc/systemd/system/web-dhcp.service
check "unit чистки" test -f /etc/systemd/system/web-dhcp-prune.service
check "таймер чистки" test -f /etc/systemd/system/web-dhcp-prune.timer
check "unit закреплений" grep -q "pxe-dhcp-fixed /var/lib/web-dhcp-labels/fixed /etc/dnsmasq.d/web-dhcp-fixed.hosts" \
  /etc/systemd/system/web-dhcp-fixed.service
check "таймер закреплений" test -f /etc/systemd/system/web-dhcp-fixed.timer
check "logrotate" test -f /etc/logrotate.d/web-dhcp
check "logrotate: конфиг верный" logrotate -d /etc/logrotate.d/web-dhcp
check "dnsmasq: диапазон" grep -q '^dhcp-range=' /etc/dnsmasq.d/web-dhcp.conf
check "dnsmasq: хук" grep -q "^dhcp-script=$D/pxe-dhcp-hook" /etc/dnsmasq.d/web-dhcp.conf
check "dnsmasq: закрепления" grep -q '^dhcp-hostsfile=/etc/dnsmasq.d/web-dhcp-fixed.hosts' /etc/dnsmasq.d/web-dhcp.conf
check "dnsmasq: конфиг верный" dnsmasq --test --conf-dir=/etc/dnsmasq.d,.dpkg-dist,.dpkg-old,.dpkg-new

echo "== запуск программы вручную"
L=$(mktemp -d)
F="$L/fixed"
mkdir -p "$L/hosts"
printf '%s %s %s %s *\n' "$(( $(date +%s) + 3600 ))" "aa:bb:cc:dd:ee:01" "192.0.2.40" "test-pc" >"$L/leases"
printf '{"mac":"aa:bb:cc:dd:ee:01","ip":"192.0.2.40","first_seen":1,"last_seen":2,"hostname":"test-pc"}' \
  >"$L/hosts/aabbccddee01.json"
DASH_LEASES="$L/leases" DASH_HOSTS_DIR="$L/hosts" DASH_LABELS_DIR="$L" DASH_FIXED_DIR="$F" \
  "$D/venv/bin/python3" -I "$D/pxe-dash.py" >/tmp/web-dhcp.log 2>&1 &
PID=$!
up=0
for _ in $(seq 100); do
    "$D/venv/bin/python3" -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:18080/api", timeout=2)' 2>/dev/null && { up=1; break; }
    sleep 0.2
done
if [ "$up" = 1 ]; then ok "отвечает на 18080"; else bad "отвечает на 18080" "$(tail -5 /tmp/web-dhcp.log)"; fi
check "страница с кнопкой закрепления" "$D/venv/bin/python3" - <<'EOF'
import urllib.request
body = urllib.request.urlopen("http://127.0.0.1:18080/", timeout=5).read().decode()
assert 'class="pin' in body and "tblcard" in body
EOF
check "закрепление IP (API)" "$D/venv/bin/python3" - <<'EOF'
import json, urllib.request
r = urllib.request.Request("http://127.0.0.1:18080/api/fix", json.dumps({"mac": "aa:bb:cc:dd:ee:01", "ip": "192.0.2.50"}).encode(),
                           {"Content-Type": "application/json"}, method="POST")
d = json.load(urllib.request.urlopen(r))
assert d == {"ok": True, "ip": "192.0.2.50"}, d
EOF
check "JSON закрепления создан" test -f "$F/aa:bb:cc:dd:ee:01.json"
"$D/venv/bin/python3" -I "$D/pxe-dhcp-fixed" "$F" /tmp/web-dhcp-fixed.hosts >/dev/null 2>&1
check "dhcp-hostsfile собран" grep -qx 'aa:bb:cc:dd:ee:01,192.0.2.50' /tmp/web-dhcp-fixed.hosts
kill "$PID" 2>/dev/null; wait "$PID" 2>/dev/null

echo "== --uninstall"
check "start.sh --uninstall" bash "$SRC/start.sh" -y --uninstall
check "unit панели удалён" test ! -e /etc/systemd/system/web-dhcp.service
check "таймер закреплений удалён" test ! -e /etc/systemd/system/web-dhcp-fixed.timer
check "конфиг dnsmasq удалён" test ! -e /etc/dnsmasq.d/web-dhcp.conf
check "dhcp-hostsfile удалён" test ! -e /etc/dnsmasq.d/web-dhcp-fixed.hosts
check "папка установки удалена" test ! -e "$D"

echo
echo "итого: ok $pass, FAIL $fail"
[ "$fail" = 0 ]
