#!/usr/bin/env python3
"""Self-contained tests for gateway.py:  python3 -I proxies/test_gateway.py  (stdlib only)"""
import asyncio
import base64
import hashlib
import json
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "common"))
import gateway  # noqa: E402

KEY = "dGhlIHNhbXBsZSBub25jZQ=="
ACCEPT = base64.b64encode(hashlib.sha1((KEY + gateway.WS_GUID).encode()).digest()).decode()


class Loop:
    """An asyncio loop in a thread, so the tests can use plain blocking calls."""
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro, timeout=20):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)


async def start_banner_echo(banner, upper):
    async def echo(r, w):
        w.write(banner)
        await w.drain()
        try:
            while True:
                d = await r.read(65536)
                if not d:
                    break
                w.write(d.upper() if upper else d)
                await w.drain()
            if w.can_write_eof():
                w.write_eof()                                   # reply to a half-close with our own EOF
        except ConnectionError:
            pass
        w.close()
    srv = await asyncio.start_server(echo, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


class Panel(BaseHTTPRequestHandler):
    """Stands in for panel/server.py and the cert server (HTTP/1.0, closes after each answer)."""
    def _answer(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        out = json.dumps({"method": self.command, "path": self.path, "body": body.decode(),
                          "headers": {k.lower(): v for k, v in self.headers.items()}}).encode()
        self.send_response(201 if self.command == "POST" else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)
    do_GET = do_POST = _answer

    def log_message(self, *a):
        pass


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def exchange(port, raw, then_send=None, expect=0, half_close=False, read_all=False, timeout=8):
    """Send raw bytes, return (head, body). body = `expect` bytes after the head, or everything until EOF."""
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(raw)
    await w.drain()
    head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout)
    body = b""
    if then_send is not None:
        w.write(then_send)
        await w.drain()
        if half_close:
            w.write_eof()
    if read_all:
        body = await asyncio.wait_for(r.read(-1), timeout)
    elif expect:
        body = await asyncio.wait_for(r.readexactly(expect), timeout)
    w.close()
    return head, body


def ws(path="/saeka-ssh", extra=""):
    return ("GET %s HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n%s\r\n" % (path, KEY, extra)).encode()


class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.L = Loop()
        cls.ssh_srv, cls.ssh_port = cls.L.run(start_banner_echo(b"SSH-2.0-test\r\n", True))
        cls.ovpn_srv, cls.ovpn_port = cls.L.run(start_banner_echo(b"", False))
        cls.panel = ThreadingHTTPServer(("127.0.0.1", 0), Panel)
        threading.Thread(target=cls.panel.serve_forever, daemon=True).start()
        cls.panel_port = cls.panel.server_address[1]
        cls.cert = ThreadingHTTPServer(("127.0.0.1", 0), Panel)
        threading.Thread(target=cls.cert.serve_forever, daemon=True).start()
        cls.cfg = gateway.Config({"SSH_TARGET": "127.0.0.1:%d" % cls.ssh_port,
                                  "OVPN_UPSTREAM_HOST": "127.0.0.1", "OVPN_UPSTREAM_PORT": str(cls.ovpn_port),
                                  "PANEL_TARGET": "127.0.0.1:%d" % cls.panel_port,
                                  "CERT_TARGET": "127.0.0.1:%d" % cls.cert.server_address[1]})
        cls.gw, cls.port = cls.L.run(cls._serve(cls.cfg))

    @staticmethod
    async def _serve(cfg, fixed=None):
        srv = await asyncio.start_server(lambda r, w: gateway.handle(r, w, cfg, fixed), "127.0.0.1", 0, limit=gateway.STREAM_LIMIT)
        return srv, srv.sockets[0].getsockname()[1]

    def go(self, *a, **kw):
        return self.L.run(exchange(self.port, *a, **kw), timeout=kw.get("timeout", 8) + 5)

    # ------------------------------------------------------------ 101
    def test_upgrade_gets_101_with_accept_and_ssh_banner(self):
        head, body = self.go(ws(), then_send=b"hello", expect=12 + 2 + 5)
        self.assertTrue(head.startswith(b"HTTP/1.1 101 Switching Protocols\r\n"))
        self.assertIn(("Sec-WebSocket-Accept: %s" % ACCEPT).encode(), head)
        self.assertIn(b"Upgrade: websocket", head)
        self.assertIn(b"Connection: Upgrade", head)
        self.assertEqual(body, b"SSH-2.0-test\r\nHELLO")

    def test_http_injector_payload_without_key_or_connection_header(self):
        for path in ("/", "/saeka-ssh", "/anything/else", "/?x=1"):
            raw = ("GET %s HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\n\r\n" % path).encode()
            head, body = self.go(raw, then_send=b"a", expect=15)
            self.assertTrue(head.startswith(b"HTTP/1.1 101"), (path, head))
            self.assertNotIn(b"Sec-WebSocket-Accept", head)         # none is invented
            self.assertEqual(body, b"SSH-2.0-test\r\nA")

    def test_odd_header_spelling_and_upgrade_token_is_echoed(self):
        raw = b"GET /saeka-ssh HTTP/1.1\r\nHost:x\r\nUPGRADE:WebSocket\r\nconnection:upgrade\r\n\r\n"
        head, _ = self.go(raw)
        self.assertTrue(head.startswith(b"HTTP/1.1 101"))
        self.assertIn(b"Upgrade: WebSocket", head)

    def test_any_method_and_absolute_form_target(self):
        head, body = self.go(b"POST http://example.com/saeka-ovpn HTTP/1.1\r\nUpgrade: websocket\r\n\r\n", then_send=b"raw", expect=3)
        self.assertTrue(head.startswith(b"HTTP/1.1 101"))
        self.assertEqual(body, b"raw")                               # routed to the OpenVPN target (no banner, no upper-casing)

    def test_subprotocol_is_echoed_for_real_websocket_clients(self):
        head, _ = self.go(ws(extra="Sec-WebSocket-Protocol: chat, superchat\r\n"))
        self.assertIn(b"Sec-WebSocket-Protocol: chat\r\n", head)

    def test_bytes_sent_right_behind_the_headers_are_kept(self):
        head, body = self.go(ws() + b"early", then_send=b"", expect=14 + 5)
        self.assertTrue(head.startswith(b"HTTP/1.1 101"))
        self.assertEqual(body, b"SSH-2.0-test\r\nEARLY")

    def test_routing_by_path(self):
        _, ssh = self.go(ws("/saeka-ssh"), then_send=b"x", expect=14 + 1)
        _, ovpn = self.go(ws("/saeka-ovpn"), then_send=b"x", expect=1)
        _, ovpn2 = self.go(ws("/saeka-ovpn/"), then_send=b"x", expect=1)
        self.assertEqual((ssh, ovpn, ovpn2), (b"SSH-2.0-test\r\nX", b"x", b"x"))

    def test_half_close_still_delivers_the_whole_answer(self):
        head, body = self.go(ws("/saeka-ovpn"), then_send=b"final words", half_close=True, read_all=True)
        self.assertTrue(head.startswith(b"HTTP/1.1 101"))
        self.assertEqual(body, b"final words")

    def test_large_transfer_both_ways_is_intact(self):
        blob = random.Random(7).randbytes(6 * 1024 * 1024)

        async def run():
            r, w = await asyncio.open_connection("127.0.0.1", self.port)
            w.write(ws("/saeka-ovpn"))
            await w.drain()
            await r.readuntil(b"\r\n\r\n")

            async def send():
                for i in range(0, len(blob), 65536):
                    w.write(blob[i:i + 65536])
                    await w.drain()
            sender = asyncio.ensure_future(send())
            got = await asyncio.wait_for(r.readexactly(len(blob)), 30)
            await sender
            w.close()
            return got
        got = self.L.run(run(), timeout=40)
        self.assertEqual(hashlib.sha256(got).digest(), hashlib.sha256(blob).digest())

    def test_many_parallel_tunnels(self):
        async def many():
            res = await asyncio.gather(*[exchange(self.port, ws(), then_send=b"n%03d" % i, expect=14 + 4) for i in range(150)])
            return [b for _, b in res]
        out = self.L.run(many(), timeout=60)
        self.assertEqual(out, [b"SSH-2.0-test\r\nN%03d" % i for i in range(150)])

    # ------------------------------------------------------------ failures are honest and bounded
    def test_dead_target_is_502_not_a_hang(self):
        cfg = gateway.Config({"SSH_TARGET": "127.0.0.1:1"})
        srv, port = self.L.run(self._serve(cfg))
        head, _ = self.L.run(exchange(port, ws()), timeout=15)
        self.assertTrue(head.startswith(b"HTTP/1.1 502"))
        self.L.loop.call_soon_threadsafe(srv.close)

    def test_unconfigured_ovpn_is_a_clear_404(self):
        cfg = gateway.Config({"SSH_TARGET": "127.0.0.1:%d" % self.ssh_port})
        srv, port = self.L.run(self._serve(cfg))
        head, body = self.L.run(exchange(port, ws("/saeka-ovpn"), read_all=True))
        self.assertTrue(head.startswith(b"HTTP/1.1 404"))
        self.assertIn(b"OVPN_UPSTREAM_HOST", body)
        head2, _ = self.L.run(exchange(port, b"GET /saeka-ovpn HTTP/1.1\r\nHost: x\r\n\r\n"))
        self.assertTrue(head2.startswith(b"HTTP/1.1 404"))
        self.L.loop.call_soon_threadsafe(srv.close)

    def test_ovpn_only_image_sends_every_path_to_openvpn(self):
        cfg = gateway.Config({"SSH_TARGET": "", "GATEWAY_DEFAULT": "ovpn", "OVPN_UPSTREAM_HOST": "127.0.0.1",
                              "OVPN_UPSTREAM_PORT": str(self.ovpn_port)})
        srv, port = self.L.run(self._serve(cfg))
        for path in ("/", "/saeka-ovpn", "/whatever"):
            head, body = self.L.run(exchange(port, ws(path), then_send=b"z", expect=1))
            self.assertTrue(head.startswith(b"HTTP/1.1 101"), path)
            self.assertEqual(body, b"z")
        head, _ = self.L.run(exchange(port, ws("/saeka-ssh")))
        self.assertTrue(head.startswith(b"HTTP/1.1 404"))
        self.L.loop.call_soon_threadsafe(srv.close)

    def test_internal_fixed_listener_ignores_the_path(self):
        srv, port = self.L.run(self._serve(self.cfg, fixed="ssh"))
        head, body = self.L.run(exchange(port, b"GET /x HTTP/1.1\r\nUpgrade: websocket\r\n\r\n", then_send=b"q", expect=15))
        self.assertTrue(head.startswith(b"HTTP/1.1 101"))
        self.assertEqual(body, b"SSH-2.0-test\r\nQ")
        self.L.loop.call_soon_threadsafe(srv.close)

    def test_garbage_oversized_and_slow_clients_do_not_kill_the_listener(self):
        head, _ = self.go(b"\x00\xff" * 100 + b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 400"))
        head, _ = self.go(b"PRI * HTTP/2.0\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 400"))
        head, _ = self.go(b"GET / HTTP/1.1\r\nX-Big: " + b"a" * 300000 + b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 431"))

        async def probe_and_leave():                                 # a bare TCP probe: connect, say nothing, leave
            r, w = await asyncio.open_connection("127.0.0.1", self.port)
            w.close()
        self.L.run(probe_and_leave())
        old, gateway.HEADER_TIMEOUT = gateway.HEADER_TIMEOUT, 0.4
        try:
            async def slow():
                r, w = await asyncio.open_connection("127.0.0.1", self.port)
                w.write(b"GET /saeka-ssh HTTP/1.1\r\n")             # never finishes the head
                await w.drain()
                return await asyncio.wait_for(r.read(-1), 5)
            self.assertEqual(self.L.run(slow()), b"")                # the gateway gave up and closed
        finally:
            gateway.HEADER_TIMEOUT = old
        head, _ = self.go(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.1 200"))

    # ------------------------------------------------------------ plain HTTP
    def test_health_and_tunnel_paths_without_upgrade(self):
        for path in ("/health", "/saeka-ssh", "/saeka-ovpn"):
            head, body = self.go(("GET %s HTTP/1.1\r\nHost: x\r\n\r\n" % path).encode(), read_all=True)
            self.assertTrue(head.startswith(b"HTTP/1.1 200 OK"), path)
            self.assertEqual(body, b"OK")

    def test_healthz_reports_reachability_without_leaking_hosts(self):
        head, body = self.go(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n", read_all=True)
        data = json.loads(body)
        self.assertEqual(data["ssh"], {"configured": True, "reachable": True})
        self.assertEqual(data["ovpn"], {"configured": True, "reachable": True})
        self.assertTrue(data["panel"]["reachable"])
        self.assertNotIn(b"127.0.0.1", body)

    def test_panel_proxy_forwards_get_and_post_and_closes(self):
        head, body = self.go(b"GET /api/state?a=1 HTTP/1.1\r\nHost: h\r\nX-Forwarded-For: 9.9.9.9\r\nConnection: keep-alive\r\n"
                             b"X-Panel-Xff: spoofed\r\n\r\n", read_all=True)
        self.assertTrue(head.startswith(b"HTTP/1.0 200") or head.startswith(b"HTTP/1.1 200"))
        seen = json.loads(body)
        self.assertEqual(seen["path"], "/api/state?a=1")
        self.assertEqual(seen["headers"]["connection"], "close")
        self.assertEqual(seen["headers"]["x-panel-xff"], "9.9.9.9")       # the spoofed one is replaced
        payload = b'{"k":"v"}'
        raw = (b"POST /api/pulse HTTP/1.1\r\nHost: h\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(payload)) + payload
        head, body = self.go(raw, read_all=True)
        self.assertIn(b" 201 ", head.split(b"\r\n")[0])
        self.assertEqual(json.loads(body)["body"], '{"k":"v"}')

    def test_panel_body_arriving_later_than_the_head(self):
        async def run():
            r, w = await asyncio.open_connection("127.0.0.1", self.port)
            w.write(b"POST /p HTTP/1.1\r\nHost: h\r\nContent-Length: 5000\r\n\r\n")
            await w.drain()
            await asyncio.sleep(0.3)                                     # the body follows the head later
            w.write(b"x" * 5000)
            await w.drain()
            data = await asyncio.wait_for(r.read(-1), 8)
            w.close()
            return data
        data = self.L.run(run())
        self.assertEqual(json.loads(data.split(b"\r\n\r\n", 1)[1])["body"], "x" * 5000)

    def test_cert_path_goes_to_the_cert_server(self):
        head, body = self.go(b"GET /cert HTTP/1.1\r\nHost: h\r\nAuthorization: Basic Zm9vOmJhcg==\r\n\r\n", read_all=True)
        data = json.loads(body)
        self.assertEqual(data["path"], "/cert")
        self.assertEqual(data["headers"]["authorization"], "Basic Zm9vOmJhcg==")

    def test_panel_down_is_a_plain_502_page(self):
        cfg = gateway.Config({"PANEL_TARGET": "127.0.0.1:1"})
        srv, port = self.L.run(self._serve(cfg))
        head, body = self.L.run(exchange(port, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", read_all=True), timeout=15)
        self.assertTrue(head.startswith(b"HTTP/1.1 502"))
        self.assertIn(b"panel", body)
        self.L.loop.call_soon_threadsafe(srv.close)

    def test_a_reused_connection_cannot_smuggle_a_tunnel_request_into_the_panel(self):
        async def run():
            r, w = await asyncio.open_connection("127.0.0.1", self.port)
            w.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")             # plain request first
            await w.drain()
            first = await asyncio.wait_for(r.read(-1), 5)              # gateway answers and closes
            w.close()
            return first
        first = self.L.run(run())
        self.assertIn(b"200", first.split(b"\r\n")[0])
        head, body = self.go(ws(), then_send=b"s", expect=15)          # the next (new) connection is a clean tunnel
        self.assertTrue(head.startswith(b"HTTP/1.1 101"))

    # ------------------------------------------------------------ config
    def test_config_validation(self):
        for env in ({"GATEWAY_DEFAULT": "nope"}, {"OVPN_UPSTREAM_HOST": "h", "OVPN_UPSTREAM_PORT": "99999"},
                    {"SSH_TARGET": "host:0"}, {"SSH_TARGET": "host:abc"}):
            with self.assertRaises(ValueError, msg=env):
                gateway.Config(env)
        c = gateway.Config({"SSH_TARGET": "", "OVPN_UPSTREAM_HOST": "10.1.2.3", "OVPN_UPSTREAM_PORT": ""})
        self.assertEqual(c.targets, {"ovpn": ("10.1.2.3", 1194)})

    def test_parse_request_edge_cases(self):
        r = gateway.parse_request(b"GET /a%20b?x=1#f HTTP/1.1\r\nHost: x\r\nX-A: 1\r\n 2\r\nX-A: 3\r\n\r\n")
        self.assertEqual((r.path, r.headers["x-a"]), ("/a%20b", "1 2, 3"))
        self.assertIsNone(gateway.parse_request(b"GET /\r\n\r\n"))
        self.assertIsNone(gateway.parse_request(b"GET / SPDY/3\r\n\r\n"))
        h2c = gateway.parse_request(b"GET / HTTP/1.1\r\nUpgrade: h2c\r\n\r\n")
        self.assertEqual(gateway.upgrade_value(h2c), "")                 # h2c is not a tunnel request


class ProcessTests(unittest.TestCase):
    """The real script, started the way the container starts it."""

    def start(self, **env):
        port = free_port()
        e = dict(os.environ, GATEWAY_PORT=str(port), GATEWAY_BIND="127.0.0.1", GATEWAY_INTERNAL="0", PYTHONUNBUFFERED="1", **env)
        p = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "common", "gateway.py")], env=e,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for _ in range(60):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                return p, port
            except OSError:
                time.sleep(0.1)
        p.kill()
        self.fail("gateway did not start: %s" % p.stderr.read().decode())

    def test_serves_tunnels_and_exits_cleanly_on_sigterm(self):
        L = Loop()
        srv, tport = L.run(start_banner_echo(b"SSH-2.0-real\r\n", True))
        p, port = self.start(SSH_TARGET="127.0.0.1:%d" % tport)
        try:
            head, body = L.run(exchange(port, ws(), then_send=b"ok", expect=14 + 2))
            self.assertTrue(head.startswith(b"HTTP/1.1 101"))
            self.assertEqual(body, b"SSH-2.0-real\r\nOK")
        finally:
            p.send_signal(signal.SIGTERM)
        self.assertEqual(p.wait(10), 0)

    def test_bad_config_stops_with_a_message(self):
        p = subprocess.run([sys.executable, "-I", os.path.join(HERE, "common", "gateway.py")],
                           env=dict(os.environ, GATEWAY_DEFAULT="bogus"), capture_output=True, timeout=10)
        self.assertEqual(p.returncode, 1)
        self.assertIn(b"GATEWAY_DEFAULT", p.stderr)

    def test_port_in_use_is_reported_not_silent(self):
        p, port = self.start(SSH_TARGET="127.0.0.1:9")
        try:
            q = subprocess.run([sys.executable, "-I", os.path.join(HERE, "common", "gateway.py")],
                               env=dict(os.environ, GATEWAY_PORT=str(port), GATEWAY_BIND="127.0.0.1", GATEWAY_INTERNAL="0"),
                               capture_output=True, timeout=10)
            self.assertEqual(q.returncode, 1)
            self.assertIn(b"cannot start", q.stderr)
        finally:
            p.terminate()
            p.wait(5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
