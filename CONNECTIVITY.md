# Connectivity notes

**Panel.** Every engine (Xray engines, SSH Gateway, OVPN Relay, REALITY Combo) serves the panel at the
service root, so opening the run.app URL in a browser shows it. Tunnel paths are unchanged.

**Xray policy.** `common/config-*.json` now set `policy.levels.0` (`connIdle 3600`, `handshake 8`,
`uplinkOnly 30`, `downlinkOnly 60`). Xray's default drops any connection idle for 300 s and cuts a
half-closed one after 2-5 s. Egress resolves IPv4 only (Cloud Run has no IPv6 egress) and uses TCP keepalives.
Clients should also raise their own idle policy; Xray clients default to 300 s too.

**SSH / OVPN bridge.** `proxies/common/ws_bridge.py` was broken (it read from a writer object, so every
connection was reset). Fixed, plus: keepalive after 30 s, three upstream connect attempts, payload sent
in the same segment as the headers is forwarded, and a half-closed session is closed after 10 s.

**Google Cloud CDN (no third party).** In `deploy.sh`'s load balancer step, type `AUTO` for a Google-only
setup with no domain: a global IP, `<ip>.sslip.io`, a Google-managed certificate (15-60 min) plus an instant
self-signed one, HTTP/3 (QUIC) and Cloud CDN on the backend. The CDN runs in `USE_ORIGIN_HEADERS` mode and
tunnel/panel responses carry no cache headers, so nothing is cached; what you gain is Google's nearest edge
and backbone. `GCP_CDN=0 ./deploy.sh` leaves Cloud CDN off. The panel then lists **GCP CDN** under Address
and SNI. The load balancer adds a monthly forwarding-rule cost. Not exercised here (no GCP access).

**Limits that no setting removes.** Cloud Run ends any request after 3600 s, so a single connection lasts
at most one hour; clients must reconnect. XHTTP `packet-up` sends separate POSTs, which only work when they
land on the same instance (use `stream-up` / `stream-one`, or `--max-instances 1`).

## Engines 7 (SSH) and 8 (OVPN relay): gateway replaces nginx

`proxies/common/gateway.py` is now the only process on `$PORT` for both images (no nginx, no
bridge hop). Any request with `Upgrade:` gets the upstream connected **first**, then
`101 Switching Protocols`; an unreachable target gives an honest `502`, an unconfigured one `404`.
`/health` -> 200, `/healthz` -> JSON self-report, `/cert` -> .ovpn download, everything else -> panel.
Tests: `python3 proxies/test_gateway.py`, `python3 proxies/test_cert_server.py`.
Not verified on real Cloud Run (no Docker/GCP in the build sandbox). The generated `.ovpn` `remote` is the VM IP.

## Finding servers across projects and accounts (broadcast code)

Every deploy takes a **broadcast code** (same code on every deploy; blank = the access key). Panels sharing a code
publish their URL, HMAC-signed with a key derived from the code, into the bucket `saeka-bc-<hash(code)>` (public
read + create-only, 30-day lifecycle). A later deploy in a new project or account derives the same bucket, reads the
signed entries, health-checks each as a Saeka panel and lists it; older panels pick the new one up on their next
10-minute round. "Find server" runs this (plus a same-project Cloud Run API scan) with no dialog and points the
links at the newest answering server; the "Servers" button still opens the full list.
Needs: `allUsers` sharing allowed on the bucket (an org policy may block it) and `roles/run.viewer` for the same-project scan.

## Panel without a password, and logins made in the panel

* **No password by default.** Without `PANEL_KEY` the panel is open: credentials and links are visible to anyone with the
  URL. Lock it with `PANEL_KEY=yourkey ./deploy.sh`.
* **"Create random login"** (card *Your logins*) makes one UUID + one password. They are accepted by every inbound:
  VLESS/VMess (UUID), Trojan/Shadowsocks (password), SSH (user = login name, same password) and the `/cert` OpenVPN
  profile download. The links and credentials in the panel switch to the selected login; "Use default" goes back to the
  deploy-time credentials.
* How it works: the list is stored in the project's panel bucket (`panel/accounts.json`); every instance applies it at
  start (`server.py --apply-once`, before Xray/sshd/gateway start) and every 4 s afterwards. Xray engines get the login
  added to each inbound's `clients` and Xray is restarted by the entrypoint loop (~2 s, only when the list changes).
  SSH users are real Unix users with a forwarding-only profile (Dropbear: `/bin/false`; OpenSSH: group `saeka-tunnel`).
* Anyone who can open an open panel can create up to 50 logins; set `PANEL_KEY` if that is not what you want.
* Not covered: the REALITY engine's own `/cert` (its Xray runs on the VM) and deploy_vm.py-only OpenVPN.

## Panel: SSH only where SSH is deployed, one login for OpenVPN

- Xray-only engines (Caddy, Envoy, Traefik, HAProxy, H2O, OpenResty): the panel shows no SSH link, no SSH
  login and no SSH row in a created login, and creates no Unix users. A login there is a UUID (VLESS/VMess)
  plus a password (Trojan/Shadowsocks).
- SSH Gateway / REALITY: a created login is also the SSH user. OVPN relay, or any engine with an OpenVPN VM:
  the same username and password also open the profile at `/cert`, and the login card shows the Cloud Run
  host together with the VM IP:port.
- Redeploying keeps the broadcast code: it defaults to the code the service already runs with, then to the
  last one used from this machine (`~/.saeka-broadcast-code`), so a redeploy never starts a new group.
