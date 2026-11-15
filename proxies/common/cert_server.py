#!/usr/bin/env python3
"""Serve the OpenVPN client profile at /cert behind HTTP Basic auth.

The profile contains a private key, so it is never served without credentials.
The same credentials are accepted from SSH_USERS (the deploy.sh convention) or
OVPN_USERS (useful when deploy_vm.py is run independently).  Environment values
are read for every request so a refreshed Cloud Run instance does not retain a
stale credential snapshot.
"""
import base64
import binascii
import hashlib
import hmac
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("CERT_PORT", "2224"))
FILENAME = "".join(
    c for c in os.environ.get("CERT_FILENAME", "saeka.ovpn")
    if c.isalnum() or c in "._-"
) or "saeka.ovpn"


# --- SHA-512 crypt ($6$), the format deploy.sh stores with `openssl passwd -6` ----------------
# Done in pure Python on purpose: the OVPN relay image has no openssl binary, so shelling out
# made every login fail. Checked against `openssl passwd -6` in proxies/test_cert_server.py.
_B64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ORDER = ((0, 21, 42), (22, 43, 1), (44, 2, 23), (3, 24, 45), (25, 46, 4), (47, 5, 26), (6, 27, 48),
          (28, 49, 7), (50, 8, 29), (9, 30, 51), (31, 52, 10), (53, 11, 32), (12, 33, 54), (34, 55, 13),
          (56, 14, 35), (15, 36, 57), (37, 58, 16), (59, 17, 38), (18, 39, 60), (40, 61, 19), (62, 20, 41))
MAX_PASSWORD = 256


def sha512_crypt(password, setting):
    """Return the $6$ hash of `password` (bytes) for `setting` ('$6$[rounds=N$]salt[$...]'), or None."""
    if not setting.startswith("$6$"):
        return None
    rest = setting[3:]
    rounds, custom = 5000, False
    if rest.startswith("rounds="):
        value, _, rest = rest[7:].partition("$")
        if not value.isdigit():
            return None
        rounds, custom = min(max(int(value), 1000), 999999999), True
    salt = rest.split("$", 1)[0][:16].encode()
    n = len(password)
    b = hashlib.sha512(password + salt + password).digest()
    a = hashlib.sha512(password + salt + (b * (n // 64 + 1))[:n])
    i = n
    while i:
        a.update(b if i & 1 else password)
        i >>= 1
    ad = a.digest()
    p = (hashlib.sha512(password * n).digest() * (n // 64 + 1))[:n]
    s = (hashlib.sha512(salt * (16 + ad[0])).digest() * (len(salt) // 64 + 1))[:len(salt)]
    c = ad
    for r in range(rounds):
        h = hashlib.sha512()
        h.update(p if r & 1 else c)
        if r % 3:
            h.update(s)
        if r % 7:
            h.update(p)
        h.update(c if r & 1 else p)
        c = h.digest()
    out = []
    for x, y, z in _ORDER:
        v = (c[x] << 16) | (c[y] << 8) | c[z]
        out.extend(_B64[(v >> (6 * k)) & 63] for k in range(4))
    v = c[63]
    out.extend(_B64[(v >> (6 * k)) & 63] for k in range(2))
    return "$6$%s%s$%s" % ("rounds=%d$" % rounds if custom else "", salt.decode(), "".join(out))


def load_profile():
    raw = os.environ.get("OVPN_PROFILE_B64", "").strip()
    if not raw:
        return None
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        print("[cert] OVPN_PROFILE_B64 is not valid base64 - /cert disabled", flush=True)
        return None
    text = data.decode("utf-8", "replace").replace("\r\n", "\n").strip() + "\n"
    if "<ca>" not in text or "remote " not in text:
        print("[cert] profile looks incomplete (no <ca> / remote) - /cert disabled", flush=True)
        return None
    return text.encode()


def _env_users():
    # SSH_USERS is the canonical deploy.sh variable. OVPN_USERS is supported
    # for deploy_vm.py-only deployments. Do not concatenate both lists: that
    # could unexpectedly authorize credentials from an unrelated deployment.
    raw_hashed = os.environ.get("CERT_USERS_HASHED", "")
    users = {}
    for pair in raw_hashed.split(","):
        user, separator, encoded = pair.strip().partition(":")
        if separator and user and encoded.startswith("$6$"):
            users[user] = encoded
    if users:
        return users

    raw_hashed = os.environ.get("SSH_USERS_HASHED", "")
    for pair in raw_hashed.split(","):
        user, separator, encoded = pair.strip().partition(":")
        if separator and user and encoded.startswith("$6$"):
            users[user.lower()] = encoded
    if users:
        return users

    raw = os.environ.get("SSH_USERS", "") or os.environ.get("OVPN_USERS", "")
    for pair in raw.split(","):
        user, sep, password = pair.strip().partition(":")
        if sep and user and password:
            users[user] = password
    return users


DYN_FILE = os.environ.get("SAEKA_DYN_USERS", "/tmp/saeka-users.json")


def dynamic_users():
    """Logins created in the panel: {user: "$6$..." hash}, written by panel/server.py (re-read on every request)."""
    out = {}
    try:
        with open(DYN_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        for user, hashed in (data.items() if isinstance(data, dict) else ()):
            if isinstance(user, str) and isinstance(hashed, str) and user and hashed.startswith("$6$"):
                out[user] = hashed
    except (OSError, ValueError):
        pass
    return out


def load_users():
    """Deploy-time users plus the ones created in the panel (deploy-time wins on a name clash)."""
    users = dynamic_users()
    users.update(_env_users())
    return users


def check_auth(header, users):
    if not header or not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:], validate=True).decode("utf-8")
        user, separator, password = decoded.partition(":")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    if not separator:
        return False

    if len(password) > MAX_PASSWORD:
        return False

    # Compare every entry instead of returning on the first match.
    ok = False
    for expected_user, expected_password in users.items():
        if expected_password.startswith("$6$"):
            result = sha512_crypt(password.encode("utf-8"), expected_password) or ""
            password_ok = hmac.compare_digest(result.encode(), expected_password.encode())
        else:
            password_ok = hmac.compare_digest(expected_password.encode(), password.encode())
        ok |= hmac.compare_digest(expected_user.encode(), user.encode()) and password_ok
    return ok


class Handler(BaseHTTPRequestHandler):
    server_version = "gateway"
    sys_version = ""

    def _send(self, code, body=b"", headers=None):
        self.send_response(code)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        profile = load_profile()
        users = load_users()
        if profile is None:
            return self._send(
                404,
                b"OpenVPN profile is not configured on this deployment.\n",
                {"Content-Type": "text/plain"},
            )
        if not users:
            return self._send(
                503,
                b"No users configured - /cert is locked.\n",
                {"Content-Type": "text/plain"},
            )
        if not check_auth(self.headers.get("Authorization"), users):
            time.sleep(1)
            return self._send(
                401,
                b"Login required.\n",
                {
                    "Content-Type": "text/plain",
                    "WWW-Authenticate": 'Basic realm="VPN profile", charset="UTF-8"',
                },
            )
        return self._send(
            200,
            profile,
            {
                "Content-Type": "application/octet-stream",
                "Content-Disposition": f'attachment; filename="{FILENAME}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    def log_message(self, *_args):
        # Never log Authorization headers or request paths.
        pass


if __name__ == "__main__":
    print("[cert] profile server started", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
