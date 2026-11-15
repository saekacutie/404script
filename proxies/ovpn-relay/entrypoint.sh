#!/bin/bash
set -e
ulimit -n 65535 || true

OVPN_UPSTREAM_HOST="${OVPN_UPSTREAM_HOST:-}"
OVPN_UPSTREAM_PORT="${OVPN_UPSTREAM_PORT:-1194}"

if [ -z "$OVPN_UPSTREAM_HOST" ]; then
    echo "[!] OVPN_UPSTREAM_HOST is not set - tunnel requests will get 404."
    echo "[!] Set it to the VM running OpenVPN (proto tcp)."
else
    echo "[+] Relaying Upgrade requests -> ${OVPN_UPSTREAM_HOST}:${OVPN_UPSTREAM_PORT}"
fi

timeout 15 python3 /opt/panel/server.py --apply-once || true          # logins created in the web panel (for /cert)
start_cert()  { python3 -u /opt/cert_server.py & CERT_PID=$!; }
start_panel() { python3 -u /opt/panel/server.py & PANEL_PID=$!; }
start_cert
start_panel

(
  while true; do
    sleep 10
    kill -0 "$CERT_PID"  2>/dev/null || { echo "[watchdog] cert server died"; start_cert; }
    kill -0 "$PANEL_PID" 2>/dev/null || { echo "[watchdog] panel died"; start_panel; }
  done
) &

wait_port() {
    local port="$1" i
    for ((i = 0; i < 40; i++)); do
        (exec 3<>"/dev/tcp/127.0.0.1/${port}") 2>/dev/null && return 0
        sleep 0.25
    done
    return 1
}
wait_port 2224 || echo "[!] cert server slow to start"
wait_port 10030 || echo "[!] panel slow to start"

export GATEWAY_DEFAULT=ovpn SSH_TARGET="" OVPN_UPSTREAM_HOST OVPN_UPSTREAM_PORT
echo "[+] Starting gateway on :${PORT:-8080}..."
exec python3 -u /opt/gateway.py
