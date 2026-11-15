#!/usr/bin/env python3
"""Self-contained tests: python3 panel/test_panel.py   (stdlib only)"""
import json, os, sys, tempfile, threading, time, unittest, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ["PANEL_KEY"] = "k3y"
os.environ["PANEL_GEOIP"] = "0"
os.environ["PANEL_STATE_FILE"] = os.path.join(tempfile.mkdtemp(), "s.json")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402


class FakeGCS(BaseHTTPRequestHandler):
    obj, gen = None, 0
    lock = threading.Lock()

    def log_message(self, *a): pass

    def do_GET(self):
        with FakeGCS.lock:
            if FakeGCS.obj is None:
                self.send_response(404); self.end_headers(); return
            b = FakeGCS.obj
            self.send_response(200); self.send_header("x-goog-generation", str(FakeGCS.gen))
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_POST(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        n = int(self.headers["Content-Length"]); body = self.rfile.read(n)
        with FakeGCS.lock:
            if int(q["ifGenerationMatch"][0]) != FakeGCS.gen:
                self.send_response(412); self.send_header("Content-Length", "0"); self.end_headers(); return
            FakeGCS.obj, FakeGCS.gen = body, FakeGCS.gen + 1
            self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")


class FakeGCS2(FakeGCS):
    """Separate object store so the registry test never shares state with the counter test."""
    obj, gen = None, 0
    lock = threading.Lock()

    def do_GET(self):
        with FakeGCS2.lock:
            if FakeGCS2.obj is None:
                self.send_response(404); self.end_headers(); return
            b = FakeGCS2.obj
            self.send_response(200); self.send_header("x-goog-generation", str(FakeGCS2.gen))
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_POST(self):
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        n = int(self.headers["Content-Length"]); body = self.rfile.read(n)
        with FakeGCS2.lock:
            if int(q["ifGenerationMatch"][0]) != FakeGCS2.gen:
                self.send_response(412); self.send_header("Content-Length", "0"); self.end_headers(); return
            FakeGCS2.obj, FakeGCS2.gen = body, FakeGCS2.gen + 1
            self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")


def peer_server(healthy=True):
    class P(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            if self.path.endswith("/api/health") and healthy:
                b = b'{"ok":true,"panel":"saeka","up":5}'; self.send_response(200)
            else:
                b = b"{}"; self.send_response(404)
            self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), P)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv



class FakeBeaconGCS(BaseHTTPRequestHandler):
    """Just enough of Cloud Storage for the broadcast bucket: create, IAM, list (paged), get, create-only upload."""
    buckets = {}        # name -> {"objs": {name: bytes}, "public": bool, "owner": project}
    block_public = False
    lock = threading.Lock()

    def log_message(self, *a): pass

    def _send(self, code, obj=b"{}"):
        b = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def _allowed(self, write=False):
        return True

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path); q = urllib.parse.parse_qs(u.query)
        parts = [urllib.parse.unquote(x) for x in u.path.split("/")]       # ['', 'storage','v1','b',B,'o',NAME]
        with FakeBeaconGCS.lock:
            b = FakeBeaconGCS.buckets.get(parts[4])
            if b is None:
                return self._send(404)
            if not b["public"] and self.headers.get("Authorization") != "Bearer " + b["owner"]:
                return self._send(403)
            if len(parts) == 6 and parts[5] == "iam":
                return self._send(200, {"bindings": [], "etag": "x"})
            if len(parts) == 6 and parts[5] == "o":
                names = sorted(n for n in b["objs"] if n.startswith(q.get("prefix", [""])[0]))
                start = int(q.get("pageToken", ["0"])[0])
                page = names[start:start + 2]                              # tiny pages: the client must follow them
                d = {"items": [{"name": n} for n in page]}
                if start + 2 < len(names):
                    d["nextPageToken"] = str(start + 2)
                return self._send(200, d)
            name = "/".join(parts[6:])
            if name in b["objs"]:
                return self._send(200, b["objs"][name])
            return self._send(404)

    def do_PUT(self):
        parts = [urllib.parse.unquote(x) for x in urllib.parse.urlsplit(self.path).path.split("/")]
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        with FakeBeaconGCS.lock:
            b = FakeBeaconGCS.buckets.get(parts[4])
            if b is None:
                return self._send(404)
            if FakeBeaconGCS.block_public:
                return self._send(412, {"error": "organization policy"})
            b["public"] = any("allUsers" in x["members"] for x in body.get("bindings", []))
            return self._send(200, body)

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path); q = urllib.parse.parse_qs(u.query)
        parts = [urllib.parse.unquote(x) for x in u.path.split("/")]
        body = self.rfile.read(int(self.headers["Content-Length"]))
        with FakeBeaconGCS.lock:
            if parts[1] == "storage" and len(parts) == 4:                  # create bucket
                name = json.loads(body)["name"]
                if name in FakeBeaconGCS.buckets:
                    return self._send(409)
                FakeBeaconGCS.buckets[name] = {"objs": {}, "public": False,
                                               "owner": (self.headers.get("Authorization") or "").replace("Bearer ", "")}
                return self._send(200, {"name": name})
            b = FakeBeaconGCS.buckets.get(parts[5])                         # upload
            if b is None:
                return self._send(404)
            if not b["public"] and self.headers.get("Authorization") != "Bearer " + b["owner"]:
                return self._send(403)
            name = q["name"][0]
            if q.get("ifGenerationMatch") == ["0"] and name in b["objs"]:
                return self._send(412)
            b["objs"][name] = body
            return self._send(200, {"name": name})

class T(unittest.TestCase):
    def test_flag(self):
        self.assertEqual(server.flag("us"), "\U0001F1FA\U0001F1F8")
        self.assertEqual(server.flag("PH"), "\U0001F1F5\U0001F1ED")
        self.assertEqual(server.flag(""), "\U0001F310")
        self.assertEqual(server.flag("x1"), "\U0001F310")

    def test_regions_complete(self):
        for r, (city, country, cc, lat, lon) in server.REGIONS.items():
            self.assertEqual(len(cc), 2, r); self.assertTrue(-90 <= lat <= 90 and -180 <= lon <= 180, r)

    def test_host_region(self):
        f = server.Where._from_host
        self.assertEqual(f("svc-123456789.us-east1.run.app")["region"], "us-east1")
        self.assertEqual(f("x-1.europe-west9.run.app:443")["region"], "europe-west9")
        self.assertEqual(f("x-1.northamerica-northeast1.run.app")["cc"], "CA")
        self.assertIsNone(f("example.com"))
        self.assertIsNone(f("svc-abc-uc.a.run.app"))

    def test_session(self):
        self.assertTrue(server.valid_session(server.make_session()))
        self.assertFalse(server.valid_session("1.deadbeef"))
        self.assertFalse(server.valid_session("9999999999.00"))
        self.assertFalse(server.valid_session("junk"))

    def test_merge_and_unique(self):
        st = server.merge_state(None, 2, ["a", "b"], {"2026-01-01": 2}, [], "n1", {"ts": time.time(), "online": 1, "vids": ["a"]})
        st = server.merge_state(st, 1, ["b", "c"], {"2026-01-01": 1}, [], "n2", {"ts": time.time(), "online": 1, "vids": ["c"]})
        self.assertEqual((st["total"], st["unique"], st["peak"]), (3, 3, 2))
        self.assertEqual(st["days"]["2026-01-01"], 3)
        self.assertEqual(set(st["nodes"]), {"n1", "n2"})

    def _store(self, port):
        os.environ["PANEL_BUCKET"] = "b"; os.environ["PANEL_GCS_TOKEN"] = "t"
        os.environ["PANEL_GCS_ENDPOINT"] = "http://127.0.0.1:%d" % port
        return server.Store()

    def test_gcs_cas_two_nodes(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeGCS); FakeGCS.obj, FakeGCS.gen = None, 0
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        a, b = self._store(srv.server_port), self._store(srv.server_port)
        self.assertEqual(a.mode, "gcs")
        for i in range(5): a.pulse("a%015d" % i, "1.1.1.1", True)
        for i in range(4): b.pulse("b%015d" % i, "2.2.2.2", True)
        b.pulse("a%015d" % 0, "2.2.2.2", True)         # same browser seen on another node -> visit, not unique
        ts = [threading.Thread(target=s.flush) for s in (a, b)]
        [t.start() for t in ts]; [t.join() for t in ts]
        a.flush(); b.flush()
        for s in (a, b):
            snap = s.snapshot()
            self.assertEqual(snap["total"], 10); self.assertEqual(snap["unique"], 9)
            self.assertEqual(snap["nodes"], 2); self.assertEqual(snap["store"], "gcs"); self.assertTrue(snap["synced"])
        self.assertEqual(snap["online"], 9)
        srv.shutdown()

    def test_gcs_down_degrades(self):
        s = self._store(1)          # nothing listens on :1
        s.pulse("c%015d" % 1, "3.3.3.3", True)
        self.assertFalse(s.flush())
        snap = s.snapshot()
        self.assertEqual(snap["total"], 1); self.assertEqual(snap["store"], "local"); self.assertFalse(snap["synced"])

    def test_gcs_permission_denied_is_explained(self):
        class Denied(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                body = json.dumps({"error": {"code": 403, "message": "sa@p.iam lacks storage.objects.get"}}).encode()
                self.send_response(403); self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Denied)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        s = self._store(srv.server_port)
        s.pulse("f" * 16, "6.6.6.6", True)
        self.assertFalse(s.flush())
        self.assertIn("HTTP 403", s.err)
        self.assertIn("lacks storage.objects.get", s.err)        # Google's own message is kept
        self.assertIn("roles/storage.objectAdmin", s.err)         # and the fix is named
        self.assertEqual(s.fail_n, 1)
        self.assertGreater(s.retry_at, time.time())               # backs off instead of hammering
        self.assertEqual(s.snapshot()["store"], "local")          # UI degrades honestly
        srv.shutdown()

    def test_visit_dedupe_and_ip_cap(self):
        os.environ.pop("PANEL_BUCKET", None)
        s = server.Store()
        self.assertTrue(s.pulse("d" * 16, "4.4.4.4", True))
        self.assertFalse(s.pulse("d" * 16, "4.4.4.4", True))      # same browser inside 30 min
        n = sum(s.pulse("e%015d" % i, "5.5.5.5", True) for i in range(40))
        self.assertEqual(n, 20)                                    # one IP can't pump the counter

    def test_endpoints_from_real_config(self):
        cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common", "config-noads.json")
        server.XRAY_CONFIG = cfg; server._cfg_cache.update(mtime=None, data=None)
        eps, _ = server.load_endpoints()
        self.assertEqual(len(eps), 21)
        self.assertEqual({e["family"] for e in eps}, {"vless", "vmess", "trojan", "ss", "ssh"})
        v = next(e for e in eps if e["tag"] == "vless-ws"); self.assertEqual((v["path"], v["cred"]["id"]), ("/vless-saeka", "saeka"))
        g = next(e for e in eps if e["tag"] == "ss-grpc"); self.assertEqual(g["service"], "ss-saeka-grpc")
        server.ENGINE = "openresty"
        self.assertFalse(server.engine_support("grpc")[0]); self.assertTrue(server.engine_support("ws")[0])
        server.ENGINE = "unknown"

    def test_registry_finds_every_deployment(self):
        """Two deployments share one registry object; each sees the other; dead / foreign ones are flagged."""
        import re
        gcs = ThreadingHTTPServer(("127.0.0.1", 0), FakeGCS2); FakeGCS2.obj, FakeGCS2.gen = None, 0
        threading.Thread(target=gcs.serve_forever, daemon=True).start()
        peer_a, peer_b = peer_server(), peer_server(healthy=False)
        saved = (server.HOST_RE, server.PEER_URL)
        server.HOST_RE = re.compile(r"^[0-9.]+:[0-9]+$"); server.PEER_URL = "http://{host}{base}"
        try:
            cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "common", "config-noads.json")
            server.XRAY_CONFIG = cfg; server._cfg_cache.update(mtime=None, data=None)
            os.environ["PANEL_REGISTRY_BUCKET"] = "reg"
            a, b = server.Registry(self._store(gcs.server_port)), server.Registry(self._store(gcs.server_port))
            a.self_host = "127.0.0.1:%d" % peer_a.server_port
            b.self_host = "127.0.0.1:%d" % peer_b.server_port
            self.assertEqual(a.mode, "gcs")
            self.assertTrue(a.heartbeat(force=True)); self.assertTrue(b.heartbeat(force=True))
            la = a.listing()
            self.assertEqual({x["host"] for x in la["servers"]}, {a.self_host, b.self_host})
            me = next(x for x in la["servers"] if x["self"]); self.assertEqual(me["host"], a.self_host); self.assertTrue(me["up"])
            other = next(x for x in la["servers"] if not x["self"])
            self.assertFalse(other["up"])                      # peer_b answers 404 -> reported down, not hidden
            self.assertTrue(other["same_login"])               # same config -> same credentials
            self.assertEqual(la["servers"][0]["host"], a.self_host)
            # manual add: a reachable panel is accepted, an unreachable one is refused
            extra = peer_server()
            a.add("127.0.0.1:%d" % extra.server_port)
            self.assertEqual(len(a.listing()["servers"]), 3)
            with self.assertRaises(ValueError): a.add("127.0.0.1:%d" % peer_b.server_port)
            with self.assertRaises(ValueError): a.add("evil.example.com")
            a.forget("127.0.0.1:%d" % extra.server_port)
            self.assertEqual(len(b.listing()["servers"]), 2)    # b sees the removal through the shared object
            with self.assertRaises(ValueError): a.forget(a.self_host)
            # a different login on another deployment is flagged
            b.mutate(lambda sv: sv[b.self_host].update(cred="deadbeef00"))
            self.assertFalse(next(x for x in a.listing()["servers"] if x["host"] == b.self_host)["same_login"])
        finally:
            server.HOST_RE, server.PEER_URL = saved
            os.environ.pop("PANEL_REGISTRY_BUCKET", None)
            for x in (gcs, peer_a, peer_b): x.shutdown()

    def test_registry_local_creates_itself(self):
        os.environ.pop("PANEL_BUCKET", None); os.environ.pop("PANEL_REGISTRY_BUCKET", None)
        os.environ["PANEL_REGISTRY_FILE"] = os.path.join(tempfile.mkdtemp(), "r.json")
        r = server.Registry(server.Store())
        self.assertEqual(r.mode, "local")
        r.note_host("my-svc-123456789.asia-southeast1.run.app")
        self.assertEqual(r.self_host, "my-svc-123456789.asia-southeast1.run.app")
        self.assertTrue(r.heartbeat(force=True))               # no registry yet -> this call creates it
        d = r.listing()
        self.assertEqual([x["host"] for x in d["servers"]], [r.self_host])
        self.assertEqual(d["servers"][0]["region"], "asia-southeast1")
        r.note_host("evil.example.com"); self.assertEqual(r.self_host, "my-svc-123456789.asia-southeast1.run.app")
        self.assertFalse(server.HOST_RE.match("a.b.example.com"))
        self.assertTrue(server.HOST_RE.match("svc-abc-uc.a.run.app"))

    def test_discovery_finds_own_url_and_sibling_panels(self):
        """Cloud Run Admin API (faked) -> own URL + every sibling that really is a Saeka panel."""
        import re
        peer_ok, peer_other = peer_server(), peer_server(healthy=False)
        me_port = peer_server().server_port
        ok_h, other_h, me_h = ("127.0.0.1:%d" % x for x in (peer_ok.server_port, peer_other.server_port, me_port))
        calls = []

        class Run(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                calls.append((self.path, self.headers.get("Authorization")))
                if self.headers.get("Authorization") != "Bearer tok":
                    self.send_response(403); self.send_header("Content-Length", "0"); self.end_headers(); return
                if "/services/mysvc" in self.path:
                    d = {"name": "projects/p1/locations/r1/services/mysvc", "uri": "https://" + me_h}
                else:
                    d = {"services": [
                        {"name": "projects/p1/locations/r1/services/mysvc", "uri": "https://" + me_h},
                        {"name": "projects/p1/locations/r1/services/sibling", "uri": "https://" + ok_h},
                        {"name": "projects/p1/locations/r2/services/not-a-panel", "uri": "https://" + other_h},
                        {"name": "projects/p1/locations/r2/services/weird", "uri": "https://evil.example.com"}]}
                b = json.dumps(d).encode(); self.send_response(200)
                self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        run = ThreadingHTTPServer(("127.0.0.1", 0), Run)
        threading.Thread(target=run.serve_forever, daemon=True).start()
        saved = (server.HOST_RE, server.PEER_URL, server.RUN_API, dict(os.environ), server.metadata)
        server.HOST_RE = re.compile(r"^[0-9.]+:[0-9]+$"); server.PEER_URL = "http://{host}{base}"
        server.RUN_API = "http://127.0.0.1:%d" % run.server_port
        os.environ.update(PANEL_GCS_TOKEN="tok", K_SERVICE="mysvc", PANEL_PROJECT_ID="p1", PANEL_REGION="r1",
                          PANEL_REGISTRY_FILE=os.path.join(tempfile.mkdtemp(), "r.json"))
        os.environ.pop("PANEL_BUCKET", None); os.environ.pop("PANEL_REGISTRY_BUCKET", None)
        try:
            r = server.Registry(server.Store()); r.beacon.code = ""        # project discovery only
            rep = r.discover()
            self.assertEqual(rep["error"], "")
            self.assertEqual(r.self_host, me_h)                       # own URL learned from the API, no Host header needed
            self.assertEqual(rep["scanned"], 4)
            self.assertEqual(rep["found"], [ok_h])                    # the non-panel and the foreign host are ignored
            self.assertEqual(rep["added"], [ok_h])
            self.assertEqual(rep["own"], me_h)
            self.assertEqual(r.discover()["added"], [])               # second run: nothing new, no duplicates
            hosts = {x["host"] for x in r.listing()["servers"]}
            self.assertEqual(hosts, {me_h, ok_h})
            # a refused API call is explained, not swallowed
            os.environ["PANEL_GCS_TOKEN"] = "wrong"
            r2 = server.Registry(server.Store()); r2.beacon.code = ""
            self.assertIn("roles/run.viewer", r2.discover()["error"])
            # not on Cloud Run / no project: clean error
            os.environ.pop("PANEL_PROJECT_ID")
            server.metadata = lambda *a, **k: (_ for _ in ()).throw(OSError("no metadata"))
            r3 = server.Registry(server.Store()); r3.beacon.code = ""
            self.assertIn("not running on Google Cloud", r3.discover()["error"])
        finally:
            server.HOST_RE, server.PEER_URL, server.RUN_API = saved[:3]
            os.environ.clear(); os.environ.update(saved[3])
            server.metadata = saved[4]
            for x in (run, peer_ok, peer_other): x.shutdown()

    def test_broadcast_finds_panels_in_other_projects_and_accounts(self):
        """Project A deploys and broadcasts; later a NEW project/account B (same code) finds A's URL - and vice versa."""
        import re
        gcs = ThreadingHTTPServer(("127.0.0.1", 0), FakeBeaconGCS)
        FakeBeaconGCS.buckets = {}; FakeBeaconGCS.block_public = False
        threading.Thread(target=gcs.serve_forever, daemon=True).start()
        peer_a, peer_b, peer_dead = peer_server(), peer_server(), peer_server(healthy=False)
        ha, hb, hd = ("127.0.0.1:%d" % x.server_port for x in (peer_a, peer_b, peer_dead))
        saved = (server.HOST_RE, server.PEER_URL, server.BEACON_API, dict(os.environ))
        server.HOST_RE = re.compile(r"^[0-9.]+:[0-9]+$"); server.PEER_URL = "http://{host}{base}"
        server.BEACON_API = "http://127.0.0.1:%d" % gcs.server_port
        os.environ.update(PANEL_BROADCAST_CODE="my-secret-code", PANEL_PROJECT_ID="projA")
        os.environ.pop("PANEL_BUCKET", None); os.environ.pop("PANEL_REGISTRY_BUCKET", None)

        def node(token, host, project):
            os.environ["PANEL_GCS_TOKEN"] = token; os.environ["PANEL_PROJECT_ID"] = project
            os.environ["PANEL_REGISTRY_FILE"] = os.path.join(tempfile.mkdtemp(), "r.json")
            r = server.Registry(server.Store()); r.self_host = host
            return r
        try:
            A = node("tokA", ha, "projA")
            rep = A.beacon.run()
            self.assertEqual(rep["error"], ""); self.assertEqual(rep["published"], ha)
            self.assertEqual(rep["seen"], [])                                    # first one on the network
            bucket = server.beacon_bucket("my-secret-code")
            self.assertTrue(FakeBeaconGCS.buckets[bucket]["public"])             # created shared, with create-only+read
            # a brand-new deployment in another account, deployed LATER, finds A on its own
            B = node("tokB", hb, "projB")
            rep = B.beacon.run()
            self.assertEqual(rep["error"], ""); self.assertEqual(rep["seen"], [ha]); self.assertEqual(rep["added"], [ha])
            self.assertIn(ha, {x["host"] for x in B.listing()["servers"]})
            self.assertEqual(next(x for x in B.listing()["servers"] if x["host"] == ha)["via"], "broadcast")
            # ...and A learns about B on its next scheduled round (no redeploy of A needed)
            self.assertEqual(A.beacon.run()["added"], [hb])
            self.assertEqual({x["host"] for x in A.listing()["servers"]}, {ha, hb})
            self.assertEqual(A.beacon.run()["added"], [])                        # idempotent, no duplicates
            B.beacon.run(); self.assertEqual(len(FakeBeaconGCS.buckets[bucket]["objs"]), 2)   # one entry per host per day
            # forged entries (right shape, wrong code) and non-panels are ignored
            evil = {"host": hd, "ts": int(time.time()), "sig": server.beacon_sig("another-code", hd, int(time.time()))}
            FakeBeaconGCS.buckets[bucket]["objs"]["h/%s/20990101" % hd] = json.dumps(evil).encode()
            FakeBeaconGCS.buckets[bucket]["objs"]["h/evil.example.com/20990101"] = b"{}"
            self.assertEqual(A.beacon.run()["seen"], [hb])
            good = {"host": hd, "ts": int(time.time())}; good["sig"] = server.beacon_sig("my-secret-code", hd, good["ts"])
            FakeBeaconGCS.buckets[bucket]["objs"]["h/%s/20990102" % hd] = json.dumps(good).encode()
            rep = A.beacon.run()                                                 # signed but not answering as a panel
            self.assertIn(hd, rep["seen"]); self.assertNotIn(hd, rep["added"])
            # a different code never sees this network
            os.environ["PANEL_BROADCAST_CODE"] = "other"
            C = node("tokC", hb, "projC"); self.assertEqual(C.beacon.run()["seen"], [])
            os.environ["PANEL_BROADCAST_CODE"] = "my-secret-code"
            # no code -> disabled with a clear reason; org policy blocking public sharing -> explained
            os.environ.pop("PANEL_BROADCAST_CODE"); os.environ.pop("PANEL_KEY", None)
            self.assertIn("no broadcast code", node("t", ha, "p").beacon.run()["error"])
            os.environ["PANEL_BROADCAST_CODE"] = "fresh-code"; FakeBeaconGCS.block_public = True
            self.assertIn("organisation policy", node("tokD", ha, "projD").beacon.run()["error"])
        finally:
            server.HOST_RE, server.PEER_URL, server.BEACON_API = saved[:3]
            os.environ.clear(); os.environ.update(saved[3])
            for x in (gcs, peer_a, peer_b, peer_dead): x.shutdown()

    def test_beacon_bucket_name_matches_deploy_sh(self):
        import subprocess, re
        name = server.beacon_bucket("abc-123_X")
        self.assertRegex(name, r"^[a-z0-9][a-z0-9-]{2,62}$")
        out = subprocess.run(["bash", "-c", 'printf %s "saeka-beacon/v1:abc-123_X" | sha256sum | cut -c1-24'],
                             capture_output=True, text=True).stdout.strip()
        self.assertEqual(name, "saeka-bc-" + out)

    def test_standalone_engines_describe_their_tunnels(self):
        saved = (server.XRAY_CONFIG, server.ENGINE, dict(os.environ))
        try:
            server.XRAY_CONFIG = "/nonexistent/config.json"; server._cfg_cache.update(mtime=None, data=None)
            os.environ.pop("OVPN_UPSTREAM_HOST", None); os.environ.pop("TCP_UPSTREAM_HOST", None)
            server.ENGINE = "ssh"
            eps, mtime = server.load_endpoints()
            self.assertIsNone(mtime); self.assertEqual([e["family"] for e in eps], ["ssh"])
            self.assertEqual(eps[0]["path"], "/saeka-ssh")
            os.environ["OVPN_UPSTREAM_HOST"] = "10.0.0.5"
            self.assertEqual([e["path"] for e in server.load_endpoints()[0]], ["/saeka-ssh", "/saeka-ovpn"])
            server.ENGINE = "ovpn"
            self.assertEqual([e["path"] for e in server.load_endpoints()[0]], ["/saeka-ovpn"])
            server.ENGINE = "reality"; os.environ["TCP_UPSTREAM_HOST"] = "1.2.3.4"
            self.assertEqual([e["family"] for e in server.load_endpoints()[0]], ["ssh", "ovpn", "tcp"])
            os.environ["SSH_USERS_HASHED"] = "bob:$6$x"; os.environ.pop("SSH_USERS", None)
            self.assertEqual(server.ssh_users()[0]["user"], "bob")
        finally:
            server.XRAY_CONFIG, server.ENGINE = saved[0], saved[1]
            os.environ.clear(); os.environ.update(saved[2]); server._cfg_cache.update(mtime=None, data=None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
