#!/usr/bin/env python3
"""Tests for cert_server.py:  python3 -I proxies/test_cert_server.py  (stdlib; uses `openssl` when present)"""
import base64
import http.client
import os
import random
import shutil
import subprocess
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "common"))
import cert_server  # noqa: E402

PROFILE = "client\ndev tun\nremote 203.0.113.7 1194\n<ca>\nABC\n</ca>\n"


def openssl_hash(password, salt, rounds=None):
    args = ["openssl", "passwd", "-6", "-salt", salt]
    if rounds:
        args = ["openssl", "passwd", "-6", "-salt", salt]  # openssl has no rounds flag for -6 before 3.x; skipped below
    return subprocess.run(args + ["-stdin"], input=password, text=True, capture_output=True, check=True).stdout.strip()


def basic(user, password):
    return "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode()).decode()


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed here")
class CryptMatchesOpenssl(unittest.TestCase):
    def test_known_vector(self):
        # the SHA-crypt specification's own test vector (Drepper)
        self.assertEqual(
            cert_server.sha512_crypt(b"Hello world!", "$6$saltstring"),
            "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEdFCoEOfaS35inz1")
        self.assertEqual(
            cert_server.sha512_crypt(b"Hello world!", "$6$rounds=10000$saltstringsaltstring"),
            "$6$rounds=10000$saltstringsaltst$OW1/O6BYHV6BcXZu8QVeXbDWra3Oeqh0sbHbbMCVNSnCM/UrjmM0Dp8vOuZeHBy/YTBmSK6H9qs/y3RnOaw5v.")

    def test_random_passwords_and_salts(self):
        rng = random.Random(1234)
        alphabet = "abcXYZ019 !@#$%^&*()_+-=[]{};:'\",.<>/?\\|`~éß漢"
        cases = ["a","p" * 63, "p" * 64, "p" * 65, "p" * 127, "p" * 128, "p" * 200]
        cases += ["".join(rng.choice(alphabet) for _ in range(rng.randint(1, 90))) for _ in range(40)]
        for pw in cases:
            salt = "".join(rng.choice("./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz") for _ in range(rng.randint(1, 16)))
            want = openssl_hash(pw, salt)
            self.assertEqual(cert_server.sha512_crypt(pw.encode(), want), want, (pw, salt))

    def test_bad_settings_are_refused(self):
        self.assertIsNone(cert_server.sha512_crypt(b"x", "$5$salt$hash"))
        self.assertIsNone(cert_server.sha512_crypt(b"x", "plain"))
        self.assertIsNone(cert_server.sha512_crypt(b"x", "$6$rounds=abc$salt"))


class AuthAndHandler(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in ("OVPN_PROFILE_B64", "SSH_USERS_HASHED", "CERT_USERS_HASHED", "SSH_USERS", "OVPN_USERS")}
        for k in self.saved:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self.saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def test_hashed_login_without_any_openssl_binary(self):
        h = cert_server.sha512_crypt(b"s3cret pass", "$6$abcdefgh")
        users = {"saeka": h}
        old_path, os.environ["PATH"] = os.environ.get("PATH", ""), ""      # no openssl, no anything
        try:
            self.assertTrue(cert_server.check_auth(basic("saeka", "s3cret pass"), users))
            self.assertFalse(cert_server.check_auth(basic("saeka", "wrong"), users))
            self.assertFalse(cert_server.check_auth(basic("other", "s3cret pass"), users))
        finally:
            os.environ["PATH"] = old_path

    def test_auth_edge_cases(self):
        users = {"a": "plainpw"}
        self.assertTrue(cert_server.check_auth(basic("a", "plainpw"), users))
        self.assertFalse(cert_server.check_auth(None, users))
        self.assertFalse(cert_server.check_auth("Bearer x", users))
        self.assertFalse(cert_server.check_auth("Basic !!!notbase64", users))
        self.assertFalse(cert_server.check_auth("Basic " + base64.b64encode(b"nocolon").decode(), users))
        self.assertFalse(cert_server.check_auth(basic("a", "x" * 5000), users))

    def test_load_users_precedence_and_lowercase(self):
        h = cert_server.sha512_crypt(b"pw", "$6$salt")
        os.environ["SSH_USERS_HASHED"] = "Bob:%s" % h
        self.assertEqual(cert_server.load_users(), {"bob": h})
        os.environ["CERT_USERS_HASHED"] = "alice:%s" % h
        self.assertEqual(cert_server.load_users(), {"alice": h})

    def serve(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), cert_server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def get(self, port, auth=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", "/cert", headers={"Authorization": auth} if auth else {})
        r = c.getresponse()
        return r.status, r.read(), r

    def test_endpoint_flow(self):
        port = self.serve()
        self.assertEqual(self.get(port)[0], 404)                                 # no profile configured
        os.environ["OVPN_PROFILE_B64"] = base64.b64encode(PROFILE.encode()).decode()
        self.assertEqual(self.get(port)[0], 503)                                 # profile but no users: locked
        os.environ["SSH_USERS_HASHED"] = "saeka:" + cert_server.sha512_crypt(b"pw!", "$6$zzzz")
        self.assertEqual(self.get(port)[0], 401)
        status, body, resp = self.get(port, basic("saeka", "nope"))
        self.assertEqual(status, 401)
        status, body, resp = self.get(port, basic("saeka", "pw!"))
        self.assertEqual(status, 200)
        self.assertEqual(body.decode(), PROFILE.strip() + "\n")
        self.assertIn("attachment", resp.getheader("Content-Disposition"))

    def test_panel_made_logins_are_accepted_and_deploy_users_win(self):
        import json, tempfile
        f = os.path.join(tempfile.mkdtemp(), "u.json")
        old, cert_server.DYN_FILE = cert_server.DYN_FILE, f
        try:
            json.dump({"made1": cert_server.sha512_crypt(b"pw-one", "$6$aa"), "bad": "plain", "saeka": cert_server.sha512_crypt(b"hijack", "$6$aa")}, open(f, "w"))
            os.environ["SSH_USERS"] = "saeka:real"
            users = cert_server.load_users()
            self.assertTrue(cert_server.check_auth(basic("made1", "pw-one"), users))
            self.assertFalse(cert_server.check_auth(basic("made1", "x"), users))
            self.assertNotIn("bad", users)
            self.assertTrue(cert_server.check_auth(basic("saeka", "real"), users))      # deploy-time entry wins a name clash
            self.assertFalse(cert_server.check_auth(basic("saeka", "hijack"), users))
            open(f, "w").write("{not json")                                              # unreadable file: ignored, never a crash
            self.assertEqual(cert_server.load_users(), {"saeka": "real"})
        finally:
            cert_server.DYN_FILE = old

    def test_incomplete_profile_stays_disabled(self):
        port = self.serve()
        os.environ["OVPN_PROFILE_B64"] = base64.b64encode(b"just text").decode()
        os.environ["SSH_USERS"] = "a:b"
        self.assertEqual(self.get(port, basic("a", "b"))[0], 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
