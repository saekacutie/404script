#!/usr/bin/env python3
"""Tunnel gateway: the single front door on $PORT for the SSH and OVPN engines.

It replaces nginx + a separate bridge process. One asyncio server answers every
request on port 8080, so there is no proxy hop that can rewrite headers or return
a 502/503 of its own.

  * Upgrade request on any path   -> connect to the target FIRST, then answer
                                     "101 Switching Protocols" and pipe raw bytes.
                                     /saeka-ssh -> SSH, /saeka-ovpn -> OpenVPN,
                                     any other path -> GATEWAY_DEFAULT (ssh | ovpn).
  * GET /health                   -> 200 OK (Cloud Run / load balancer check)
  * GET /healthz                  -> JSON: which targets accept connections
  * GET /cert                     -> the OpenVPN profile server (Basic auth there)
  * everything else               -> the web panel on 127.0.0.1:10030

HTTP Injector / NPV Tunnel style clients send "GET <path> HTTP/1.1" with
"Upgrade: websocket" and expect a 101 followed by an unmodified byte stream (this
is deliberately not RFC 6455 framing). Bytes that arrive right behind the request
headers are kept and forwarded. When the client sent a Sec-WebSocket-Key the
101 carries the matching Sec-WebSocket-Accept; when it did not, none is invented.

Environment
  PORT / GATEWAY_PORT   listen port, default 8080          GATEWAY_BIND  default 0.0.0.0
  GATEWAY_DEFAULT       ssh | ovpn: target for upgrades on other paths (default ssh)
  SSH_TARGET            host:port of the SSH server, default 127.0.0.1:2200 ("" = off)
  OVPN_UPSTREAM_HOST / OVPN_UPSTREAM_PORT   OpenVPN server (default port 1194)
  PANEL_TARGET          default 127.0.0.1:10030      CERT_TARGET  default 127.0.0.1:2224
  GATEWAY_INTERNAL      1 (default): also listen on 127.0.0.1:2222 (ssh) and :2223 (ovpn)
                        so the panel's port probes keep working
  GATEWAY_LOG           error (default) | info | debug
"""
import asyncio
import base64
import hashlib
import json
import os
import re
import signal
import socket
import sys
import time

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
BUF = 65536
STREAM_LIMIT = 262144
MAX_HEAD = 65536
HEADER_TIMEOUT = 30
CONNECT_TIMEOUT = 8
CONNECT_TRIES = 3
BACKEND_TIMEOUT = 5
HTTP_TIMEOUT = 300
HALF_CLOSE_GRACE = 10

STARTED = time.time()
LOG_LEVELS = {"error": 0, "info": 1, "debug": 2}
LOG_LEVEL = LOG_LEVELS.get(os.environ.get("GATEWAY_LOG", "error").lower(), 0)
STATS = {"active": 0, "total": 0, "failed": 0}

REASONS = {200: "OK", 400: "Bad Request", 404: "Not Found", 431: "Request Header Fields Too Large",
           502: "Bad Gateway", 505: "HTTP Version Not Supported"}
HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "upgrade", "x-panel-xff"}


def log(msg, level="error"):
    if LOG_LEVELS[level] <= LOG_LEVEL:
        print("[gateway] %s" % msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ helpers
def tune(writer):
    """Low latency and dead-peer detection, so idle tunnels stay alive end to end."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 4)):
            opt = getattr(socket, name, None)
            if opt is not None:
                sock.setsockopt(socket.IPPROTO_TCP, opt, value)
    except OSError:
        pass


def response(status, body=b"", ctype="text/plain; charset=utf-8"):
    if isinstance(body, str):
        body = body.encode()
    head = ("HTTP/1.1 %d %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\n\r\n" % (status, REASONS[status], ctype, len(body)))
    return head.encode() + body


async def finish(writer, payload=b""):
    try:
        if payload:
            writer.write(payload)
            await writer.drain()
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 5)
    except (AttributeError, ConnectionError, OSError, asyncio.TimeoutError):
        pass


class Request:
    __slots__ = ("method", "target", "version", "path", "lines", "headers")


def parse_request(head):
    """Parse a request head; returns None when it is not HTTP/1.x."""
    lines = head.decode("latin-1").split("\r\n")
    first = lines[0].split(" ")
    if len(first) != 3 or not first[2].startswith("HTTP/1."):
        return None
    req = Request()
    req.method, req.target, req.version = first
    req.lines = []
    for line in lines[1:]:
        if not line:
            continue
        if line[0] in " \t" and req.lines:          # obsolete line folding: join to the previous header
            req.lines[-1] = req.lines[-1] + " " + line.strip()
        elif ":" in line:
            req.lines.append(line)
    req.headers = {}
    for line in req.lines:
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        req.headers[key] = (req.headers[key] + ", " + value) if key in req.headers else value
    target = req.target
    if "://" in target[:12]:                          # absolute-form: http://host/path
        target = "/" + target.split("://", 1)[1].partition("/")[2]
    req.path = re.split(r"[?#]", target, 1)[0] or "/"
    return req


def upgrade_value(req):
    value = req.headers.get("upgrade", "").strip()
    if not value or value.lower().startswith("h2c"):
        return ""
    return value


def switching_response(req):
    """101 as a real WebSocket server would send it. The Accept header only
    appears when the client sent a key; none is invented otherwise."""
    out = ("HTTP/1.1 101 Switching Protocols\r\n"
           "Upgrade: %s\r\n"
           "Connection: Upgrade\r\n" % (upgrade_value(req).split(",")[0].strip() or "websocket"))
    key = req.headers.get("sec-websocket-key", "").strip()
    if key:
        digest = hashlib.sha1((key + WS_GUID).encode("ascii", "ignore")).digest()
        out += "Sec-WebSocket-Accept: %s\r\n" % base64.b64encode(digest).decode()
    proto = req.headers.get("sec-websocket-protocol", "").split(",")[0].strip()
    if proto and re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", proto):
        out += "Sec-WebSocket-Protocol: %s\r\n" % proto
    return (out + "\r\n").encode()


def split_hostport(value, default_host=""):
    value = str(value).strip()
    if not value:
        return None
    host, sep, port = value.rpartition(":")
    if not sep:
        host, port = default_host, value
    host = host.strip("[]") or default_host
    port = int(port)
    if not host or not 1 <= port <= 65535:
        raise ValueError("bad host:port %r" % value)
    return host, port


async def connect(host, port, timeout=CONNECT_TIMEOUT, tries=CONNECT_TRIES, label=""):
    last = None
    for attempt in range(tries):
        try:
            return await asyncio.wait_for(asyncio.open_connection(host, port, limit=STREAM_LIMIT), timeout)
        except (OSError, asyncio.TimeoutError) as exc:
            last = exc
            if attempt + 1 < tries:
                await asyncio.sleep(0.25 * (attempt + 1))
    log("%s: cannot reach %s:%s (%r)" % (label or "upstream", host, port, last))
    return None


async def pump(reader, writer, counter, slot):
    """Copy reader -> writer until EOF or error, then pass the EOF on."""
    try:
        while True:
            data = await reader.read(BUF)
            if not data:
                break
            counter[slot] += len(data)
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (ConnectionError, OSError, RuntimeError):
        pass


async def relay(areader, awriter, breader, bwriter, grace=HALF_CLOSE_GRACE):
    """Full-duplex pipe. When one side finishes its sending, the other side gets the
    EOF and a short grace period to finish; then everything is closed."""
    counter = [0, 0]
    tasks = [asyncio.ensure_future(pump(areader, bwriter, counter, 0)),
             asyncio.ensure_future(pump(breader, awriter, counter, 1))]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if pending:
            await asyncio.wait(pending, timeout=grace)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return counter


def close_quietly(*writers):
    for w in writers:
        if w is not None:
            try:
                w.close()
            except Exception:
                pass


# -------------------------------------------------------------------- config
class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.targets = {}
        ssh = split_hostport(env.get("SSH_TARGET", "127.0.0.1:2200"))
        if ssh:
            self.targets["ssh"] = ssh
        ovh = env.get("OVPN_UPSTREAM_HOST", "").strip()
        if ovh:
            self.targets["ovpn"] = (ovh, int(env.get("OVPN_UPSTREAM_PORT", "1194") or "1194"))
            if not 1 <= self.targets["ovpn"][1] <= 65535:
                raise ValueError("OVPN_UPSTREAM_PORT out of range")
        self.default = env.get("GATEWAY_DEFAULT", "ssh").strip().lower()
        if self.default not in ("ssh", "ovpn"):
            raise ValueError("GATEWAY_DEFAULT must be ssh or ovpn")
        self.panel = split_hostport(env.get("PANEL_TARGET", "127.0.0.1:10030"))
        self.cert = split_hostport(env.get("CERT_TARGET", "127.0.0.1:2224"))
        self.health_cache = (0.0, None)

    def route(self, path):
        if path == "/saeka-ovpn" or path.startswith("/saeka-ovpn/"):
            return "ovpn"
        if path == "/saeka-ssh" or path.startswith("/saeka-ssh/"):
            return "ssh"
        return self.default


NOT_CONFIGURED = {
    "ssh": "The SSH server is not enabled on this deployment.\n",
    "ovpn": "OpenVPN is not configured on this deployment (OVPN_UPSTREAM_HOST is not set).\n",
}


async def probe(target):
    if not target:
        return None
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(target[0], target[1]), 1.5)
        w.close()
        return True
    except (OSError, asyncio.TimeoutError):
        return False


async def health_json(cfg):
    stamp, cached = cfg.health_cache
    if cached is not None and time.time() - stamp < 2:
        return cached
    targets = {"ssh": cfg.targets.get("ssh"), "ovpn": cfg.targets.get("ovpn"), "panel": cfg.panel, "cert": cfg.cert}
    names = list(targets)
    results = await asyncio.gather(*[probe(targets[n]) for n in names])
    body = {"status": "ok", "uptime": int(time.time() - STARTED), "tunnels": dict(STATS)}
    for name, ok in zip(names, results):
        body[name] = {"configured": ok is not None, "reachable": bool(ok)}
    body = json.dumps(body, separators=(",", ":")).encode()
    cfg.health_cache = (time.time(), body)
    return body


# ------------------------------------------------------------------ handlers
async def proxy_http(creader, cwriter, req, backend, label):
    """Forward one plain HTTP request to a local backend and relay the answer.
    The backend leg is always Connection: close, so a reused client connection can
    never carry a later tunnel request into the wrong place."""
    conn = await connect(backend[0], backend[1], timeout=BACKEND_TIMEOUT, tries=2, label=label)
    if conn is None:
        return await finish(cwriter, response(502, "%s is not ready yet, try again in a moment.\n" % label))
    breader, bwriter = conn
    kept = [ln for ln in req.lines if ln.partition(":")[0].strip().lower() not in HOP_BY_HOP]
    kept.append("Connection: close")
    if label == "panel" and req.headers.get("x-forwarded-for"):
        kept.append("X-Panel-Xff: %s" % req.headers["x-forwarded-for"])
    head = "%s %s %s\r\n%s\r\n\r\n" % (req.method, req.target, req.version, "\r\n".join(kept))
    counter = [0, 0]
    upload = None
    try:
        bwriter.write(head.encode("latin-1"))
        await bwriter.drain()
        # The request body (if any) flows up in the background; the answer is read
        # until the backend closes, with no tunnel grace period that could cut it short.
        upload = asyncio.ensure_future(pump(creader, bwriter, counter, 0))
        await asyncio.wait_for(pump(breader, cwriter, counter, 1), HTTP_TIMEOUT)
    except (ConnectionError, OSError, asyncio.TimeoutError):
        pass
    finally:
        if upload is not None:
            upload.cancel()
            await asyncio.gather(upload, return_exceptions=True)
        close_quietly(bwriter)


async def tunnel(creader, cwriter, req, name, target):
    conn = await connect(target[0], target[1], label=name)
    if conn is None:
        STATS["failed"] += 1
        return await finish(cwriter, response(502, "The %s server did not answer. See the container log.\n" % name.upper()))
    ureader, uwriter = conn
    tune(uwriter)
    STATS["active"] += 1
    STATS["total"] += 1
    started = time.time()
    counter = [0, 0]
    try:
        cwriter.write(switching_response(req))
        await cwriter.drain()
        log("%s tunnel open (%s)" % (name, req.path), "debug")
        counter = await relay(creader, cwriter, ureader, uwriter)
    finally:
        STATS["active"] -= 1
        close_quietly(uwriter)
        log("%s tunnel closed after %.1fs, %d bytes up, %d down" % (name, time.time() - started, counter[0], counter[1]), "debug")


async def handle(creader, cwriter, cfg, fixed=None):
    try:
        tune(cwriter)
        try:
            head = await asyncio.wait_for(creader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT)
        except asyncio.LimitOverrunError:
            return await finish(cwriter, response(431, "Request headers are too large.\n"))
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
            return await finish(cwriter)            # a bare TCP probe or a client that left
        if len(head) > MAX_HEAD:
            return await finish(cwriter, response(431, "Request headers are too large.\n"))
        req = parse_request(head)
        if req is None:
            return await finish(cwriter, response(400, "Send an HTTP/1.1 request.\n"))

        name = fixed or cfg.route(req.path)
        if upgrade_value(req):
            target = cfg.targets.get(name)
            if target is None:
                return await finish(cwriter, response(404, NOT_CONFIGURED[name]))
            return await tunnel(creader, cwriter, req, name, target)

        path = req.path
        if fixed or path in ("/saeka-ssh", "/saeka-ovpn"):
            return await finish(cwriter, response(200, "OK") if name in cfg.targets else response(404, NOT_CONFIGURED[name]))
        if path == "/health":
            return await finish(cwriter, response(200, "OK"))
        if path == "/healthz":
            return await finish(cwriter, response(200, await health_json(cfg), "application/json"))
        if path == "/cert":
            return await proxy_http(creader, cwriter, req, cfg.cert, "cert server")
        return await proxy_http(creader, cwriter, req, cfg.panel, "panel")
    except (ConnectionError, OSError):
        pass
    except asyncio.CancelledError:
        raise
    except Exception as exc:                          # one bad client must never take the listener down
        log("unexpected error: %r" % (exc,))
    finally:
        close_quietly(cwriter)


async def serve(cfg, host, port, ready=None):
    async def _handle(r, w):
        await handle(r, w, cfg)

    servers = [await asyncio.start_server(_handle, host, port, limit=STREAM_LIMIT, backlog=2048)]
    log("listening on %s:%s  targets=%s default=%s" % (host, port, {k: "%s:%s" % v for k, v in cfg.targets.items()}, cfg.default), "info")
    if os.environ.get("GATEWAY_INTERNAL", "1") != "0":
        for fixed, iport in (("ssh", 2222), ("ovpn", 2223)):
            if fixed not in cfg.targets:
                continue

            async def _fixed(r, w, fixed=fixed):
                await handle(r, w, cfg, fixed)
            try:
                servers.append(await asyncio.start_server(_fixed, "127.0.0.1", iport, limit=STREAM_LIMIT, backlog=512))
            except OSError as exc:
                log("internal listener 127.0.0.1:%d unavailable: %r" % (iport, exc))
    if ready is not None:
        ready.set()
    await asyncio.gather(*[s.serve_forever() for s in servers])


def reap_children():
    """PID 1 adopts orphaned children; collect them so they do not pile up as zombies."""
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except (ChildProcessError, OSError):
        pass


async def amain():
    cfg = Config()
    host = os.environ.get("GATEWAY_BIND", "0.0.0.0")
    port = int(os.environ.get("GATEWAY_PORT") or os.environ.get("PORT") or "8080")
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    if os.getpid() == 1:
        try:
            loop.add_signal_handler(signal.SIGCHLD, reap_children)
        except (NotImplementedError, RuntimeError):
            pass
    task = asyncio.ensure_future(serve(cfg, host, port))
    waiter = asyncio.ensure_future(stop.wait())
    done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    if task in done:
        task.result()                                 # a startup failure (port in use ...) must be visible
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def main():
    try:
        asyncio.run(amain())
    except (ValueError, OSError) as exc:
        print("[gateway] cannot start: %s" % exc, file=sys.stderr, flush=True)
        sys.exit(1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
