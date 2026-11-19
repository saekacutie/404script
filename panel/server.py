#!/usr/bin/env python3
"""
SAEKA PANEL - backend  (python3 stdlib only, no pip packages)

Runs next to the proxy engine inside the same container and listens on
127.0.0.1:10030.  Every engine forwards ONE prefix to it: /saeka-panel
Nothing else on the proxy side is touched, so a crash or restart of this
process can never affect VLESS / VMess / Trojan / Shadowsocks / SSH traffic.

What it does
  * serves the single-file UI (index.html)
  * reads the REAL credentials + inbounds from /etc/xray/config.json on every
    request (mtime-cached), builds endpoint data for share links, and probes
    each inbound with a real TCP connect
  * detects the real region: Cloud Run / GCE metadata server -> run.app
    hostname -> GeoIP of the egress IP
  * counts visits / online visitors; totals are persisted in a GCS object
    (PANEL_BUCKET, optimistic concurrency so several Cloud Run instances can
    share one counter) or a local file when no bucket is configured
  * secrets (credentials, visitor locations) only after login with PANEL_KEY (when one is set; without it the panel is open)
"""
import base64
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = ""                    # the panel lives at the service root: https://<service>.run.app/
LEGACY_BASE = "/saeka-panel"   # old deployments / bookmarks keep working
HERE = os.path.dirname(os.path.abspath(__file__))
STARTED = time.time()

BIND = os.environ.get("PANEL_BIND", "127.0.0.1")
PORT = int(os.environ.get("PANEL_PORT", "10030"))
XRAY_CONFIG = os.environ.get("XRAY_CONFIG", "/etc/xray/config.json")
ENGINE = os.environ.get("PANEL_ENGINE", "unknown").lower()
INDEX_FILE = os.environ.get("PANEL_INDEX", os.path.join(HERE, "index.html"))
GEOIP_ON = os.environ.get("PANEL_GEOIP", "1") != "0"
SESSION_TTL = 12 * 3600
VISIT_GAP = 30 * 60          # same browser inside 30 min = same visit
ONLINE_WINDOW = 15           # seconds since last pulse = "online now"
NODE_WINDOW = 30             # other instances' presence stays valid this long


def log(*a):
    print("[panel]", *a, flush=True)


# --------------------------------------------------------------------------
# Regions (GCP). city, country, ISO-3166 alpha-2, lat, lon
# --------------------------------------------------------------------------
REGIONS = {
    "us-central1": ("Council Bluffs, Iowa", "United States", "US", 41.26, -95.86),
    "us-east1": ("Moncks Corner, South Carolina", "United States", "US", 33.20, -80.01),
    "us-east4": ("Ashburn, Virginia", "United States", "US", 39.04, -77.49),
    "us-east5": ("Columbus, Ohio", "United States", "US", 39.96, -82.99),
    "us-south1": ("Dallas, Texas", "United States", "US", 32.78, -96.80),
    "us-west1": ("The Dalles, Oregon", "United States", "US", 45.59, -121.18),
    "us-west2": ("Los Angeles, California", "United States", "US", 34.05, -118.24),
    "us-west3": ("Salt Lake City, Utah", "United States", "US", 40.76, -111.89),
    "us-west4": ("Las Vegas, Nevada", "United States", "US", 36.17, -115.14),
    "northamerica-northeast1": ("Montreal", "Canada", "CA", 45.50, -73.57),
    "northamerica-northeast2": ("Toronto", "Canada", "CA", 43.65, -79.38),
    "northamerica-south1": ("Queretaro", "Mexico", "MX", 20.59, -100.39),
    "southamerica-east1": ("Sao Paulo", "Brazil", "BR", -23.55, -46.63),
    "southamerica-west1": ("Santiago", "Chile", "CL", -33.45, -70.67),
    "europe-west1": ("St. Ghislain", "Belgium", "BE", 50.45, 3.82),
    "europe-west2": ("London", "United Kingdom", "GB", 51.51, -0.13),
    "europe-west3": ("Frankfurt", "Germany", "DE", 50.11, 8.68),
    "europe-west4": ("Eemshaven", "Netherlands", "NL", 53.44, 6.83),
    "europe-west6": ("Zurich", "Switzerland", "CH", 47.38, 8.54),
    "europe-west8": ("Milan", "Italy", "IT", 45.46, 9.19),
    "europe-west9": ("Paris", "France", "FR", 48.86, 2.35),
    "europe-west10": ("Berlin", "Germany", "DE", 52.52, 13.40),
    "europe-west12": ("Turin", "Italy", "IT", 45.07, 7.69),
    "europe-north1": ("Hamina", "Finland", "FI", 60.57, 27.20),
    "europe-north2": ("Stockholm", "Sweden", "SE", 59.33, 18.07),
    "europe-central2": ("Warsaw", "Poland", "PL", 52.23, 21.01),
    "europe-southwest1": ("Madrid", "Spain", "ES", 40.42, -3.70),
    "asia-east1": ("Changhua County", "Taiwan", "TW", 24.07, 120.54),
    "asia-east2": ("Hong Kong", "Hong Kong", "HK", 22.32, 114.17),
    "asia-northeast1": ("Tokyo", "Japan", "JP", 35.68, 139.69),
    "asia-northeast2": ("Osaka", "Japan", "JP", 34.69, 135.50),
    "asia-northeast3": ("Seoul", "South Korea", "KR", 37.57, 126.98),
    "asia-south1": ("Mumbai", "India", "IN", 19.08, 72.88),
    "asia-south2": ("Delhi", "India", "IN", 28.61, 77.21),
    "asia-southeast1": ("Jurong West", "Singapore", "SG", 1.35, 103.82),
    "asia-southeast2": ("Jakarta", "Indonesia", "ID", -6.21, 106.85),
    "asia-southeast3": ("Bangkok", "Thailand", "TH", 13.76, 100.50),
    "australia-southeast1": ("Sydney", "Australia", "AU", -33.87, 151.21),
    "australia-southeast2": ("Melbourne", "Australia", "AU", -37.81, 144.96),
    "me-central1": ("Doha", "Qatar", "QA", 25.29, 51.53),
    "me-central2": ("Dammam", "Saudi Arabia", "SA", 26.43, 50.10),
    "me-west1": ("Tel Aviv", "Israel", "IL", 32.09, 34.78),
    "africa-south1": ("Johannesburg", "South Africa", "ZA", -26.20, 28.05),
}
REGION_RE = re.compile(r"^[a-z]+(?:-[a-z]+)*[0-9]+$")


def flag(cc):
    """ISO alpha-2 -> emoji flag (regional indicator pair)."""
    if not cc or not re.fullmatch(r"[A-Za-z]{2}", cc):
        return "\U0001F310"
    return "".join(chr(0x1F1E6 + ord(c) - 65) for c in cc.upper())


def region_info(region, source):
    row = REGIONS.get(region)
    if not row:
        return None
    city, country, cc, lat, lon = row
    return {"region": region, "city": city, "country": country, "cc": cc,
            "flag": flag(cc), "lat": lat, "lon": lon, "source": source}


# --------------------------------------------------------------------------
# small http helper (used for metadata / geoip / GCS)
# --------------------------------------------------------------------------
def http_get(url, headers=None, timeout=2.0):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def metadata(path, timeout=1.2):
    return http_get("http://metadata.google.internal/computeMetadata/v1/" + path,
                    {"Metadata-Flavor": "Google"}, timeout).strip()


def is_public_ip(s):
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return False
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or
                ip.is_multicast or ip.is_reserved or ip.is_unspecified)


# --------------------------------------------------------------------------
# server / region detection
# --------------------------------------------------------------------------
class Where:
    def __init__(self):
        self.lock = threading.Lock()
        self.busy = threading.Lock()
        self.info = None
        self.provider = "Self-hosted"
        self.checked = 0.0
        self.next_try = 0.0

    @staticmethod
    def _from_host(host_hint):
        """<service>-<number>.<region>.run.app -> region (no network needed)."""
        m = re.search(r"\.([a-z]+(?:-[a-z]+)*[0-9]+)\.run\.app$", (host_hint or "").split(":")[0].lower())
        return region_info(m.group(1), "hostname") if m else None

    def _detect(self):
        env = os.environ.get("PANEL_REGION", "").strip().lower()
        if env and region_info(env, "env"):
            return region_info(env, "env"), "Google Cloud"
        # 1. metadata server (Cloud Run: instance/region, GCE: instance/zone)
        try:
            region = metadata("instance/region").rsplit("/", 1)[-1]
            info = region_info(region, "metadata")
            if info:
                return info, ("Google Cloud Run" if os.environ.get("K_SERVICE") else "Google Cloud")
            if REGION_RE.match(region):
                return {"region": region, "city": region, "country": "", "cc": "",
                        "flag": flag(""), "lat": None, "lon": None, "source": "metadata"}, "Google Cloud"
        except Exception:
            pass
        try:
            zone = metadata("instance/zone").rsplit("/", 1)[-1]
            info = region_info(zone.rsplit("-", 1)[0], "metadata")
            if info:
                return info, "Google Compute Engine"
        except Exception:
            pass
        # 2. GeoIP of our own egress address (VPS etc.)
        if GEOIP_ON:
            try:
                d = json.loads(http_get(
                    "http://ip-api.com/json/?fields=status,country,countryCode,regionName,city,lat,lon",
                    timeout=3.0))
                if d.get("status") == "success":
                    cc = d.get("countryCode", "")
                    return {"region": (d.get("city") or d.get("regionName") or "").lower() or "unknown",
                            "city": ", ".join(x for x in (d.get("city"), d.get("regionName")) if x),
                            "country": d.get("country", ""), "cc": cc, "flag": flag(cc),
                            "lat": d.get("lat"), "lon": d.get("lon"), "source": "geoip"}, "Self-hosted"
            except Exception:
                pass
        return None, "Self-hosted"

    def get(self, host_hint=None):
        with self.lock:
            now = time.time()
            if self.info is not None and now - self.checked < 900:
                return self.info, self.provider
            if self.info is None:                       # instant answer from the hostname
                quick = self._from_host(host_hint)
                if quick:
                    self.info, self.provider = quick, "Google Cloud Run"
            if now < self.next_try:
                return self.info, self.provider
        if not self.busy.acquire(blocking=False):      # another thread is already detecting
            return self.info, self.provider
        try:
            info, provider = self._detect()
            with self.lock:
                if info:
                    self.info, self.provider = info, provider
                    self.checked = time.time()
                else:
                    self.next_try = time.time() + 30
        finally:
            self.busy.release()
        with self.lock:
            return self.info, self.provider


WHERE = Where()


# --------------------------------------------------------------------------
# xray config -> endpoints
# --------------------------------------------------------------------------
_cfg_cache = {"mtime": None, "data": None}
VARIANTS = (("-ws", "ws"), ("-hu", "hu"), ("-xh", "xh"), ("-grpc", "grpc"), ("-h2", "h2"))
FAMILY = {"vless": "vless", "vmess": "vmess", "trojan": "trojan", "shadowsocks": "ss"}


def engine_support(variant):
    """(supported, note) for a transport on the running engine."""
    if ENGINE == "openresty" and variant in ("grpc", "h2"):
        return False, "OpenResty/nginx cannot serve gRPC or H2 on one cleartext port (returns 501)."
    if ENGINE == "haproxy" and variant in ("grpc", "h2"):
        return True, "HAProxy on Cloud Run: gRPC/H2 only works if the service was deployed with --use-http2."
    return True, ""


def hide_ssh():
    """Xray-only deployments (Caddy, Envoy, ...) show no SSH anywhere in the panel: no SSH link, no SSH
    login, no SSH row in a created login. SSH Gateway and REALITY engines are the SSH products."""
    return ENGINE in ("openresty", "haproxy", "caddy", "envoy", "h2o", "traefik")  # == XRAY_ENGINES


def ovpn_on():
    """OpenVPN is part of this deployment (a VM was attached, or it is the OVPN relay engine)."""
    return ENGINE != "unknown" and not hide_ssh() and bool(os.environ.get("OVPN_UPSTREAM_HOST", "").strip())


def ovpn_vm():
    """host:port of the OpenVPN VM (the 'VM IP' half of Cloud Run + VM), or ''."""
    host = os.environ.get("OVPN_UPSTREAM_HOST", "").strip()
    port = "".join(c for c in os.environ.get("OVPN_UPSTREAM_PORT", "1194") if c.isdigit()) or "1194"
    return "%s:%s" % (host, port) if host else ""


def standalone_endpoints():
    """SSH Gateway / OVPN Relay / REALITY engines have no Xray config: describe the
    tunnels they do run, so the panel shows real passes instead of an empty list."""
    out = []
    if ENGINE in ("ssh", "reality"):
        out.append({"tag": "ssh-ws", "port": 2222, "network": "ws", "family": "ssh", "variant": "ws",
                    "path": "/saeka-ssh", "label": "SSH over WebSocket", "supported": True, "note": ""})
    if ENGINE in ("ssh", "ovpn", "reality") and os.environ.get("OVPN_UPSTREAM_HOST"):
        out.append({"tag": "ovpn-ws", "port": 2223, "network": "ws", "family": "ovpn", "variant": "ws",
                    "path": "/saeka-ovpn", "label": "OpenVPN over WebSocket", "supported": True,
                    "vm": ovpn_vm(),
                    "note": "Profile download: /cert (same username and password)"})
    if ENGINE == "reality" and os.environ.get("TCP_UPSTREAM_HOST"):
        out.append({"tag": "tcp-ws", "port": 2225, "network": "ws", "family": "tcp", "variant": "ws",
                    "path": "/saeka-tcp", "label": "TCP relay", "supported": True, "note": ""})
    return out


def load_endpoints():
    try:
        st = os.stat(XRAY_CONFIG)
    except OSError:
        return standalone_endpoints(), None
    if _cfg_cache["mtime"] == st.st_mtime and _cfg_cache["data"] is not None:
        return _cfg_cache["data"], st.st_mtime
    with open(XRAY_CONFIG, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    out = []
    for ib in cfg.get("inbounds", []):
        proto = ib.get("protocol", "")
        tag = ib.get("tag", "")
        ss = ib.get("streamSettings", {}) or {}
        net = ss.get("network", "tcp")
        settings = ib.get("settings", {}) or {}
        ep = {"tag": tag, "port": ib.get("port"), "network": net}
        if tag == "api-in":                       # Xray's own control port, never a user route
            continue
        if proto == "dokodemo-door":
            if hide_ssh():
                continue
            ep.update(family="ssh", variant="ws", path=(ss.get("wsSettings") or {}).get("path", "/saeka-ssh"),
                      label="SSH over WebSocket")
            ep["supported"], ep["note"] = True, ""
            out.append(ep)
            continue
        if proto not in FAMILY:
            continue
        variant = next((v for suf, v in VARIANTS if tag.endswith(suf)), net)
        ep["family"] = FAMILY[proto]
        ep["variant"] = variant
        if net == "ws":
            ep["path"] = (ss.get("wsSettings") or {}).get("path", "/")
        elif net == "httpupgrade":
            ep["path"] = (ss.get("httpupgradeSettings") or {}).get("path", "/")
        elif net in ("xhttp", "splithttp"):
            x = ss.get("xhttpSettings") or ss.get("splithttpSettings") or {}
            ep["path"] = x.get("path", "/")
            ep["mode"] = x.get("mode", "auto")
        elif net == "grpc":
            ep["service"] = (ss.get("grpcSettings") or {}).get("serviceName", "")
        clients = settings.get("clients") or []
        c = clients[0] if clients else {}
        if proto in ("vless", "vmess"):
            ep["cred"] = {"id": c.get("id", "")}
        elif proto == "trojan":
            ep["cred"] = {"password": c.get("password", "")}
        else:
            ep["cred"] = {"password": c.get("password", ""), "method": c.get("method", "aes-256-gcm")}
        ep["supported"], ep["note"] = engine_support(variant)
        out.append(ep)
    _cfg_cache.update(mtime=st.st_mtime, data=out)
    return out, st.st_mtime


def tcp_probe(port):
    t0 = time.perf_counter()
    try:
        with socket.create_connection(("127.0.0.1", int(port)), 0.5):
            return True, round((time.perf_counter() - t0) * 1000, 1)
    except Exception:
        return False, None


def probe_all(endpoints):
    if not endpoints:
        return
    with ThreadPoolExecutor(max_workers=8) as ex:
        for ep, (ok, ms) in zip(endpoints, ex.map(lambda e: tcp_probe(e["port"]), endpoints)):
            ep["up"], ep["probe_ms"] = ok, ms


def ssh_users():
    out = []
    if hide_ssh():
        return out
    for pair in filter(None, os.environ.get("SSH_USERS", os.environ.get("SSH_USERS_HASHED", "")).split(",")):
        user, _, pw = pair.partition(":")
        if user:
            out.append({"user": user, "password": pw})
    return out


# --------------------------------------------------------------------------
# visitor geo (best effort, cached, never blocks the proxy)
# --------------------------------------------------------------------------
class Geo:
    def __init__(self):
        self.cache = {}
        self.lock = threading.Lock()
        self.gate = threading.Lock()
        self.last_call = 0.0

    def lookup(self, ip, block=False):
        if not GEOIP_ON or not ip or not is_public_ip(ip):
            return None
        with self.lock:
            hit = self.cache.get(ip)
            if hit and time.time() - hit["ts"] < 6 * 3600:
                return hit
        if not block:
            threading.Thread(target=self._fetch, args=(ip,), daemon=True).start()
            return None
        return self._fetch(ip, timeout=1.6)

    def _fetch(self, ip, timeout=3.0):
        with self.gate:                      # free tier is ~45 req/min
            wait = 1.5 - (time.time() - self.last_call)
            if wait > 0:
                time.sleep(wait)
            self.last_call = time.time()
            try:
                d = json.loads(http_get(
                    "http://ip-api.com/json/%s?fields=status,countryCode,city,lat,lon" % ip, timeout=timeout))
            except Exception:
                d = {}
        if d.get("status") != "success":
            rec = {"cc": "", "city": "", "lat": None, "lon": None, "ts": time.time()}
        else:
            rec = {"cc": d.get("countryCode", ""), "city": d.get("city", ""),
                   "lat": round(float(d["lat"]) * 2) / 2, "lon": round(float(d["lon"]) * 2) / 2,
                   "ts": time.time()}
        with self.lock:
            if len(self.cache) > 2000:
                self.cache.clear()
            self.cache[ip] = rec
        return rec


GEO = Geo()


# --------------------------------------------------------------------------
# shared visit store
# --------------------------------------------------------------------------
def today():
    return time.strftime("%Y-%m-%d", time.gmtime())


def empty_state():
    return {"v": 1, "since": int(time.time()), "total": 0, "unique": 0, "peak": 0,
            "days": {}, "vids": [], "feed": [], "nodes": {}}


def merge_state(remote, d_total, d_vids, d_days, d_feed, iid, node_entry):
    """Pure merge of this node's pending deltas into the shared state."""
    st = remote if isinstance(remote, dict) and remote.get("v") == 1 else empty_state()
    st.setdefault("days", {}); st.setdefault("vids", []); st.setdefault("feed", []); st.setdefault("nodes", {})
    st["total"] = int(st.get("total", 0)) + d_total
    known = set(st["vids"])
    fresh = []
    for v in d_vids:
        if v not in known:
            known.add(v)
            fresh.append(v)
    st["unique"] = int(st.get("unique", 0)) + len(fresh)
    st["vids"] = (st["vids"] + fresh)[-5000:]
    for d, n in d_days.items():
        st["days"][d] = int(st["days"].get(d, 0)) + n
    for d in sorted(st["days"])[:-30]:
        del st["days"][d]
    st["feed"] = sorted(st["feed"] + d_feed, key=lambda e: e.get("t", 0))[-20:]
    now = time.time()
    st["nodes"][iid] = node_entry
    st["nodes"] = {k: v for k, v in st["nodes"].items() if now - v.get("ts", 0) < 120}
    live = set()
    for v in st["nodes"].values():
        if now - v.get("ts", 0) < NODE_WINDOW:
            live.update(v.get("vids", []))
    st["peak"] = max(int(st.get("peak", 0)), len(live))
    return st


def explain_gcs_error(e):
    """One readable line for a failed GCS call: HTTP status + Google's own message,
    plus the usual fix for permission errors (the bare 'HTTP Error 403: Forbidden'
    that urllib gives says nothing about which identity or bucket was refused)."""
    if isinstance(e, urllib.error.HTTPError):
        msg = ""
        try:
            msg = json.loads(e.read().decode("utf-8", "replace")).get("error", {}).get("message", "")
        except Exception:
            pass
        hint = ""
        if e.code in (401, 403):
            hint = (" -> the service's runtime service account needs roles/storage.objectAdmin "
                    "on the PANEL_BUCKET bucket")
        elif e.code == 404:
            hint = " -> the PANEL_BUCKET bucket does not exist"
        return "HTTP %d%s%s" % (e.code, (": " + msg) if msg else "", hint)
    return "%s: %s" % (type(e).__name__, e)


def explain_run_error(e):
    """Turn a Cloud Run Admin API failure into one sentence that says what to fix."""
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (401, 403):
            return ("HTTP %d: the service account may not read Cloud Run services - enable run.googleapis.com "
                    "and grant it roles/run.viewer" % e.code)
        if e.code == 404:
            return "HTTP 404: the Cloud Run service or project was not found"
        return "HTTP %d from the Cloud Run API" % e.code
    if isinstance(e, RuntimeError):
        return str(e)
    return "%s: %s" % (type(e).__name__, e)


class Store:
    def __init__(self):
        self.lock = threading.RLock()
        self.fail_n = 0          # consecutive failed syncs (drives the retry backoff)
        self.retry_at = 0.0      # don't try again before this time
        self.iid = secrets.token_hex(3)
        self.bucket = os.environ.get("PANEL_BUCKET", "").strip()
        self.obj = os.environ.get("PANEL_OBJECT", "panel/state.json")
        self.gcs_base = os.environ.get("PANEL_GCS_ENDPOINT", "https://storage.googleapis.com").rstrip("/")
        self.file = os.environ.get("PANEL_STATE_FILE", "/tmp/saeka-panel-state.json")
        self.mode = "gcs" if self.bucket else "local"
        self.view = empty_state()
        self.vidset = set()
        self.d_total = 0
        self.d_vids = []
        self.d_days = {}
        self.d_feed = []
        self.presence = {}       # vid -> {"t", "ip"}
        self.last_visit = {}     # vid -> ts of last counted visit (this node)
        self.ip_visits = {}      # ip -> [ts...]
        self.dirty = False
        self.ok = None
        self.err = ""
        self.last_sync = 0.0
        self._tok = None
        self._tok_exp = 0.0
        self._load_local_boot()

    # ---- boot: load whatever we have so numbers show instantly
    def _load_local_boot(self):
        try:
            with open(self.file, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            if st.get("v") == 1 and self.mode == "local":
                self.view = st
                self.vidset = set(st.get("vids", []))
        except Exception:
            pass

    # ---- GCS io
    def _token(self):
        env = os.environ.get("PANEL_GCS_TOKEN")
        if env:
            return env
        if self._tok and time.time() < self._tok_exp - 60:
            return self._tok
        d = json.loads(metadata("instance/service-accounts/default/token", timeout=2.0))
        self._tok = d["access_token"]
        self._tok_exp = time.time() + int(d.get("expires_in", 300))
        return self._tok

    def _gcs_req(self, url, data=None, ctype=None):
        h = {"Authorization": "Bearer " + self._token()}
        if ctype:
            h["Content-Type"] = ctype
        req = urllib.request.Request(url, data=data, headers=h, method="POST" if data is not None else "GET")
        return urllib.request.urlopen(req, timeout=6)

    def _gcs_get(self, obj=None):
        url = "%s/storage/v1/b/%s/o/%s?alt=media" % (
            self.gcs_base, urllib.parse.quote(self.bucket, safe=""), urllib.parse.quote(obj or self.obj, safe=""))
        try:
            with self._gcs_req(url) as r:
                return json.loads(r.read().decode()), int(r.headers.get("x-goog-generation", "0") or 0)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None, 0
            raise

    def _gcs_put(self, data, gen, obj=None):
        url = "%s/upload/storage/v1/b/%s/o?uploadType=media&name=%s&ifGenerationMatch=%d" % (
            self.gcs_base, urllib.parse.quote(self.bucket, safe=""), urllib.parse.quote(obj or self.obj, safe=""), gen)
        with self._gcs_req(url, json.dumps(data).encode(), "application/json"):
            return True

    # ---- flush
    def flush(self):
        with self.lock:
            dt, dv, dd, df = self.d_total, list(self.d_vids), dict(self.d_days), list(self.d_feed)
            now = time.time()
            live = [v for v, p in self.presence.items() if now - p["t"] <= ONLINE_WINDOW]
            node = {"ts": now, "online": len(live), "vids": live[:200]}
        try:
            if self.mode == "gcs":
                merged = None
                for _ in range(6):
                    remote, gen = self._gcs_get()
                    merged = merge_state(remote, dt, dv, dd, df, self.iid, node)
                    try:
                        self._gcs_put(merged, gen)
                        break
                    except urllib.error.HTTPError as e:
                        if e.code != 412:
                            raise
                        merged = None
                if merged is None:
                    raise RuntimeError("GCS write kept losing the race")
            else:
                try:
                    with open(self.file, "r", encoding="utf-8") as fh:
                        remote = json.load(fh)
                except Exception:
                    remote = None
                merged = merge_state(remote, dt, dv, dd, df, self.iid, node)
                tmp = self.file + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(merged, fh)
                os.replace(tmp, self.file)
        except Exception as e:
            with self.lock:
                self.ok, self.err = False, explain_gcs_error(e)
                self.fail_n += 1
                # back off 2s, 4s, 8s ... capped at 60s so a permission problem
                # doesn't hammer the metadata server and GCS every flusher tick
                self.retry_at = time.time() + min(60, 2 ** self.fail_n)
            log("sync failed:", self.err)
            return False
        with self.lock:
            self.fail_n, self.retry_at = 0, 0.0
            self.d_total -= dt
            sent = set(dv)
            self.d_vids = [v for v in self.d_vids if v not in sent]
            for d, n in dd.items():
                left = self.d_days.get(d, 0) - n
                if left > 0:
                    self.d_days[d] = left
                else:
                    self.d_days.pop(d, None)
            self.d_feed = [e for e in self.d_feed if e not in df]
            self.view = merged
            self.vidset = set(merged.get("vids", []))
            self.ok, self.err, self.last_sync = True, "", time.time()
            self.dirty = bool(self.d_total or self.d_vids)
        return True

    # ---- events
    def pulse(self, vid, ip, newvisit, geo=None):
        now = time.time()
        with self.lock:
            self.presence[vid] = {"t": now, "ip": ip}
            if len(self.presence) > 5000:
                self._prune(now)
            if not newvisit or now - self.last_visit.get(vid, 0) < VISIT_GAP:
                return False
            hist = [t for t in self.ip_visits.get(ip, []) if now - t < 3600]
            if len(hist) >= 20:                      # one address can't pump the counter
                self.ip_visits[ip] = hist
                return False
            hist.append(now)
            self.ip_visits[ip] = hist
            self.last_visit[vid] = now
            self.d_total += 1
            day = today()
            self.d_days[day] = self.d_days.get(day, 0) + 1
            if vid not in self.vidset and vid not in self.d_vids:
                self.d_vids.append(vid)
            entry = {"t": int(now)}
            if geo and geo.get("cc"):
                entry.update(cc=geo["cc"], city=geo.get("city", ""))
            self.d_feed.append(entry)
            self.dirty = True
            return True

    def _prune(self, now):
        self.presence = {v: p for v, p in self.presence.items() if now - p["t"] < 120}
        self.last_visit = {v: t for v, t in self.last_visit.items() if now - t < VISIT_GAP}
        self.ip_visits = {i: [t for t in ts if now - t < 3600] for i, ts in self.ip_visits.items()
                          if any(now - t < 3600 for t in ts)}

    def snapshot(self, with_people=False):
        now = time.time()
        with self.lock:
            self._prune(now) if int(now) % 20 == 0 else None
            local = [v for v, p in self.presence.items() if now - p["t"] <= ONLINE_WINDOW]
            live = set(local)
            nodes = 1
            for nid, n in self.view.get("nodes", {}).items():
                if nid != self.iid and now - n.get("ts", 0) < NODE_WINDOW:
                    live.update(n.get("vids", []))
                    nodes += 1
            v = self.view
            day = today()
            days = dict(v.get("days", {}))
            for d, n in self.d_days.items():
                days[d] = days.get(d, 0) + n
            series = []
            for i in range(13, -1, -1):
                d = time.strftime("%Y-%m-%d", time.gmtime(now - i * 86400))
                series.append([d, days.get(d, 0)])
            out = {
                "total": int(v.get("total", 0)) + self.d_total,
                "unique": int(v.get("unique", 0)) + len([x for x in self.d_vids if x not in self.vidset]),
                "today": days.get(day, 0),
                "online": len(live),
                "peak": max(int(v.get("peak", 0)), len(live)),
                "since": v.get("since"),
                "series": series,
                "store": self.mode if self.ok is not False else "local",
                "synced": self.ok, "nodes": nodes,
            }
            if with_people:
                people = []
                for vid in local:
                    g = GEO.lookup(self.presence[vid]["ip"])
                    if g and g.get("lat") is not None:
                        people.append({"cc": g["cc"], "flag": flag(g["cc"]), "city": g["city"],
                                       "lat": g["lat"], "lon": g["lon"]})
                out["visitors"] = people
                feed = list(v.get("feed", [])) + [e for e in self.d_feed if e not in v.get("feed", [])]
                feed = sorted(feed, key=lambda e: e.get("t", 0))[-12:][::-1]
                out["feed"] = [dict(e, flag=flag(e.get("cc", ""))) for e in feed]
            return out


STORE = Store()


# --------------------------------------------------------------------------
# server registry: every panel-deployed *.run.app service registers itself in
# one shared object, so "Find server" can list all of them (same credentials,
# same paths) and the links can be pointed at any one of them.
# --------------------------------------------------------------------------
HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62})(?:\.[a-z0-9-]{1,40}){1,2}\.run\.app$")
PEER_URL = os.environ.get("PANEL_PEER_URL", "https://{host}{base}")     # tests point this at 127.0.0.1
REG_STALE = 7 * 86400          # a server that has been down this long is dropped from the list
REG_BEAT = 300                 # own heartbeat interval
RUN_API = os.environ.get("PANEL_RUN_API", "https://run.googleapis.com").rstrip("/")   # tests point this at 127.0.0.1
DISCOVER_ON = os.environ.get("PANEL_DISCOVER", "1") != "0"
BEACON_API = os.environ.get("PANEL_BEACON_API", "https://storage.googleapis.com").rstrip("/")   # tests point this at 127.0.0.1
BEACON_EVERY = 600             # re-broadcast / re-listen interval
BEACON_TTL = 14 * 86400        # a broadcast older than this is ignored


def cred_fingerprint(eps):
    """Short hash of the credentials + routes this server accepts. Equal fingerprints = same login works."""
    rows = sorted(json.dumps([e.get("tag"), e.get("path") or e.get("service"), e.get("cred")], sort_keys=True)
                  for e in eps if e.get("cred"))
    return hashlib.sha256("\n".join(rows).encode()).hexdigest()[:10] if rows else ""


class Registry:
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.bucket = os.environ.get("PANEL_REGISTRY_BUCKET", "").strip() or store.bucket
        self.obj = os.environ.get("PANEL_REGISTRY_OBJECT", "panel/servers.json")
        self.file = os.environ.get("PANEL_REGISTRY_FILE", "/tmp/saeka-panel-servers.json")
        self.mode = "gcs" if self.bucket else "local"
        self.self_host = os.environ.get("PANEL_PUBLIC_HOST", "").strip().lower()
        self.err = ""
        self.beat_at = 0.0
        self.checks = {}         # host -> (time, result)
        self.beacon = Beacon(self)

    # ---- storage (GCS object with generation precondition, or a local file)
    def _read(self):
        if self.mode == "gcs":
            url = "%s/storage/v1/b/%s/o/%s?alt=media" % (
                self.store.gcs_base, urllib.parse.quote(self.bucket, safe=""), urllib.parse.quote(self.obj, safe=""))
            try:
                with self.store._gcs_req(url) as r:
                    return json.loads(r.read().decode()), int(r.headers.get("x-goog-generation", "0") or 0)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return {}, 0
                raise
        try:
            with open(self.file, "r", encoding="utf-8") as fh:
                return json.load(fh), 0
        except Exception:
            return {}, 0

    def _write(self, data, gen):
        if self.mode == "gcs":
            url = "%s/upload/storage/v1/b/%s/o?uploadType=media&name=%s&ifGenerationMatch=%d" % (
                self.store.gcs_base, urllib.parse.quote(self.bucket, safe=""), urllib.parse.quote(self.obj, safe=""), gen)
            with self.store._gcs_req(url, json.dumps(data).encode(), "application/json"):
                return
        tmp = "%s.%d.%s.tmp" % (self.file, os.getpid(), secrets.token_hex(3))   # unique: never clobbers a parallel writer
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.file)

    @staticmethod
    def _norm(d):
        sv = d.get("servers") if isinstance(d, dict) else None
        out = {}
        for h, e in (sv or {}).items():
            if isinstance(e, dict) and HOST_RE.match(str(h)):
                out[h] = e
        return {"v": 1, "servers": out}

    def mutate(self, fn):
        """Read-modify-write with retry on a lost race; returns the stored document."""
        with self.lock:
            for _ in range(8):
                raw, gen = self._read()
                doc = self._norm(raw)
                if fn(doc["servers"]) is False:
                    return doc
                try:
                    self._write(doc, gen)
                    self.err = ""
                    return doc
                except urllib.error.HTTPError as e:
                    if e.code != 412:
                        raise
            raise RuntimeError("registry write kept losing the race")

    def read(self):
        with self.lock:
            return self._norm(self._read()[0])["servers"]

    # ---- own identity
    def note_host(self, host):
        h = (host or "").split(":")[0].strip().lower()
        svc = (os.environ.get("K_SERVICE") or "").lower()
        if svc and not h.startswith(svc + "-"):
            return                       # a forged Host / X-Forwarded-Host can't register someone else's name
        if not self.self_host and HOST_RE.match(h):
            self.self_host = h
            threading.Thread(target=self.heartbeat, kwargs={"force": True}, daemon=True).start()

    # ---- Cloud Run discovery (Admin API v2, authenticated with this service's own identity)
    def _ids(self):
        """(project id, region) of this deployment; env overrides first, then the metadata server."""
        project = os.environ.get("PANEL_PROJECT_ID", "").strip() or metadata("project/project-id", timeout=2.0)
        region = os.environ.get("PANEL_REGION", "").strip().lower() or metadata("instance/region", timeout=2.0).rsplit("/", 1)[-1]
        return project, region

    @staticmethod
    def _project():
        return os.environ.get("PANEL_PROJECT_ID", "").strip() or metadata("project/project-id", timeout=2.0)

    def _run_get(self, path):
        req = urllib.request.Request(RUN_API + path, headers={"Authorization": "Bearer " + self.store._token(),
                                                              "User-Agent": "saeka-panel/discover"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    @staticmethod
    def _hosts_of(svc):
        """Every run.app host a Cloud Run service answers on (new and old URL format), `uri` first."""
        urls = ([svc.get("uri")] if svc.get("uri") else []) + list(svc.get("urls") or [])
        out = []
        for u in urls:
            h = urllib.parse.urlsplit(str(u)).netloc.lower()
            if HOST_RE.match(h) and h not in out:
                out.append(h)
        return out

    def own_url(self):
        """This service's real URL straight from the Cloud Run API (None when not on Cloud Run / not allowed)."""
        svc = os.environ.get("K_SERVICE")
        if not svc:
            return None
        project, region = self._ids()
        d = self._run_get("/v2/projects/%s/locations/%s/services/%s" % (
            urllib.parse.quote(project, safe=""), urllib.parse.quote(region, safe=""), urllib.parse.quote(svc, safe="")))
        hosts = self._hosts_of(d)
        return hosts[0] if hosts else None

    def find_self(self):
        if self.self_host:
            return self.self_host
        svc = os.environ.get("K_SERVICE")
        if svc:
            try:
                h = self.own_url()
                if h:
                    self.self_host = h
                    return h
            except Exception as e:
                self.err = "cannot read the service URL from the Cloud Run API: %s" % explain_run_error(e)
            try:                                  # fallback: the deterministic URL (service-PROJECTNUMBER.region.run.app)
                num = metadata("project/numeric-project-id", timeout=2.0)
                region = metadata("instance/region", timeout=2.0).rsplit("/", 1)[-1]
                h = "%s-%s.%s.run.app" % (svc.lower(), num, region)
                if HOST_RE.match(h):
                    self.self_host = h
            except Exception as e:
                self.err = "cannot work out this service's URL: %s" % e
        return self.self_host

    def discover(self):
        """Find this service's URL, every Saeka panel in the same project (Cloud Run Admin API) and every panel
        broadcasting the same code in ANY project or account. Returns a report dict."""
        rep = {"own": "", "scanned": 0, "found": [], "added": [], "error": "", "broadcast": None}
        try:
            self._discover_project(rep)
        except Exception as e:
            rep["error"] = explain_run_error(e)
        if not rep["own"]:
            rep["own"] = self.find_self()
        rep["broadcast"] = self.beacon.run()
        rep["own"] = rep["own"] or self.self_host
        rep["added"] = rep["added"] + rep["broadcast"]["added"]
        if rep["broadcast"]["error"] and not rep["error"] and not rep["broadcast"]["added"] and self.beacon.code:
            rep["error"] = "broadcast: " + rep["broadcast"]["error"]
        return rep

    def _discover_project(self, rep):
        try:
            project, _region = self._ids()
        except Exception as e:
            raise RuntimeError("not running on Google Cloud (no project id): %s" % e)
        if os.environ.get("K_SERVICE"):
            own = self.own_url()
            if own:
                self.self_host = own
        rep["own"] = self.find_self()
        services, tok = [], ""
        for _ in range(5):                                   # at most 5 pages of 100 services
            q = "pageSize=100" + ("&pageToken=" + urllib.parse.quote(tok, safe="") if tok else "")
            d = self._run_get("/v2/projects/%s/locations/-/services?%s" % (urllib.parse.quote(project, safe=""), q))
            services += [x for x in d.get("services", []) if isinstance(x, dict)]
            tok = d.get("nextPageToken") or ""
            if not tok:
                break
        rep["scanned"] = len(services)
        cand = {}
        for sv in services:
            name = str(sv.get("name", ""))                   # projects/P/locations/R/services/NAME
            for h in self._hosts_of(sv)[:1]:
                if h != self.self_host:
                    cand[h] = name.split("/")[-1]
        with ThreadPoolExecutor(max_workers=8) as ex:
            res = dict(zip(cand, ex.map(check_peer, cand)))
        rep["found"] = sorted(h for h in cand if res[h]["up"])
        now = int(time.time())

        def put(sv):
            for h in rep["found"]:
                if h not in sv:
                    info = Where._from_host(h) or {}
                    sv[h] = {"host": h, "region": info.get("region", ""), "service": cand[h], "engine": "", "cred": "",
                             "ts": now, "first": now, "manual": False, "via": "project"}
                    rep["added"].append(h)
            if not rep["added"]:
                return False
        self.mutate(put)

    def heartbeat(self, force=False):
        host = self.find_self()
        if not host:
            return False
        if not force and time.time() - self.beat_at < REG_BEAT:
            return True
        try:
            eps, _ = load_endpoints()
        except Exception:
            eps = []
        info = Where._from_host(host) or {}
        now = int(time.time())
        mine = {"host": host, "region": info.get("region", ""), "service": os.environ.get("K_SERVICE", ""),
                "engine": ENGINE, "cred": cred_fingerprint(eps), "ts": now, "node": STORE.iid}

        def put(sv):
            old = sv.get(host) or {}
            mine["first"] = old.get("first", now)
            mine["manual"] = False
            sv[host] = dict(old, **mine)
        try:
            self.mutate(put)
            self.beat_at = time.time()
            return True
        except Exception as e:
            self.err = explain_gcs_error(e)
            log("registry heartbeat failed:", self.err)
            return False

    # ---- manual add / forget
    def add(self, host):
        host = (host or "").strip().lower().split("://")[-1].split("/")[0]
        if not HOST_RE.match(host):
            raise ValueError("That is not a Cloud Run host (expected name-123.region.run.app)")
        res = check_peer(host)
        if not res["up"]:
            raise ValueError("%s did not answer as a Saeka panel (%s)" % (host, res["err"] or "no answer"))
        info = Where._from_host(host) or {}

        def put(sv):
            if host not in sv:
                sv[host] = {"host": host, "region": info.get("region", ""), "service": "", "engine": "",
                            "cred": "", "ts": int(time.time()), "first": int(time.time()), "manual": True}
        self.mutate(put)
        self.checks.pop(host, None)

    def forget(self, host):
        host = (host or "").strip().lower()
        if host == self.self_host:
            raise ValueError("This is the server you are on; it cannot be removed")
        def drop(sv):
            if host not in sv:
                return False
            del sv[host]
        self.mutate(drop)
        self.checks.pop(host, None)

    # ---- listing with live health checks
    def _check(self, host):
        c = self.checks.get(host)
        if c and time.time() - c[0] < 15:
            return c[1]
        res = check_peer(host)
        self.checks[host] = (time.time(), res)
        return res

    def listing(self):
        self.heartbeat()
        try:
            sv = self.read()
            err = ""
        except Exception as e:
            sv, err = {}, explain_gcs_error(e)
        me = self.self_host
        if me and me not in sv:
            sv = dict(sv); sv[me] = {"host": me, "ts": int(time.time())}
        hosts = list(sv)
        peers = [h for h in hosts if h != me]
        with ThreadPoolExecutor(max_workers=8) as ex:
            res = dict(zip(peers, ex.map(self._check, peers)))
        eps, _ = load_endpoints()
        mine_fp = cred_fingerprint(eps)
        now = time.time()
        out, dead = [], []
        for h in hosts:
            e = sv[h]
            info = Where._from_host(h) or region_info(e.get("region", ""), "registry") or {}
            r = {"up": True, "ms": 0, "err": ""} if h == me else res[h]
            fp = e.get("cred", "")
            if not r["up"] and now - (e.get("ts") or e.get("seen") or now) > REG_STALE and h != me:
                dead.append(h)
            out.append({"host": h, "self": h == me, "up": r["up"], "ms": r["ms"], "err": r["err"],
                        "region": info.get("region", ""), "city": info.get("city", ""), "country": info.get("country", ""),
                        "cc": info.get("cc", ""), "service": e.get("service", ""), "engine": e.get("engine", ""),
                        "seen": int(e.get("ts") or e.get("seen") or 0), "manual": bool(e.get("manual")), "since": int(e.get("first") or e.get("ts") or 0), "via": e.get("via", ""),
                        "same_login": (not fp or not mine_fp or fp == mine_fp)})
        if dead:
            def drop(s):
                for h in dead:
                    s.pop(h, None)
            try:
                self.mutate(drop)
            except Exception:
                pass
            out = [o for o in out if o["host"] not in dead]
        out.sort(key=lambda o: (not o["self"], not o["up"], o["region"], o["host"]))
        return {"self": me, "servers": out, "store": self.mode, "error": err or self.err}


def check_peer(host, timeout=4.0):
    """Health-check another panel. Only hosts that passed HOST_RE ever get here."""
    t0 = time.time()
    last = {"up": False, "ms": None, "err": "no answer"}
    for base in (BASE, LEGACY_BASE):         # servers deployed before the move still answer on the old path
        url = PEER_URL.format(host=host, base=base) + "/api/health"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "saeka-panel/registry"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read(4096).decode("utf-8", "replace"))
            if isinstance(d, dict) and d.get("ok") is True and d.get("panel") == "saeka":
                return {"up": True, "ms": int((time.time() - t0) * 1000), "err": ""}
            last = {"up": False, "ms": None, "err": "not a Saeka panel"}
        except urllib.error.HTTPError as e:
            last = {"up": False, "ms": None, "err": "HTTP %d" % e.code}
        except Exception as e:
            last = {"up": False, "ms": None, "err": "no answer (%s)" % type(e).__name__}
            break                              # host unreachable: the second path would fail the same way
    return last



# --------------------------------------------------------------------------
# Broadcast beacon: finds panels in OTHER projects / accounts.
#
# Every deployment that shares the same broadcast code publishes its own URL into a
# Cloud Storage bucket whose name is derived from that code (bucket names are global, so
# any project can reach it).  A deployment made later - in a new project or a new
# account - derives the same bucket, reads the entries and learns every URL.
# Entries are HMAC-signed with a key derived from the code, so an outsider who merely
# finds the bucket cannot plant URLs; every candidate is also health-checked as a panel.
# --------------------------------------------------------------------------
def beacon_bucket(code):
    return "saeka-bc-" + hashlib.sha256(("saeka-beacon/v1:" + code).encode()).hexdigest()[:24]


def beacon_sig(code, host, ts):
    key = hashlib.sha256(("saeka-beacon-sign/v1:" + code).encode()).digest()
    return hmac.new(key, ("%s|%d" % (host, ts)).encode(), hashlib.sha256).hexdigest()


class Beacon:
    def __init__(self, registry):
        self.reg = registry
        self.code = (os.environ.get("PANEL_BROADCAST_CODE") or os.environ.get("PANEL_KEY") or "").strip()
        self.bucket = beacon_bucket(self.code) if self.code else ""
        self.last = {}

    def _req(self, method, path, body=None, ctype=None):
        """-> (status, bytes). Sends this service's token when it has one; retries anonymously if the token is rejected."""
        for use_token in (True, False):
            h = {"User-Agent": "saeka-panel/beacon"}
            if use_token:
                try:
                    h["Authorization"] = "Bearer " + self.reg.store._token()
                except Exception:
                    continue
            if ctype:
                h["Content-Type"] = ctype
            req = urllib.request.Request(BEACON_API + path, data=body, headers=h, method=method)
            try:
                with urllib.request.urlopen(req, timeout=8) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                if e.code == 401 and use_token:
                    continue
                return e.code, e.read()[:2000]
        return 0, b""

    def _b(self):
        return urllib.parse.quote(self.bucket, safe="")

    def ensure_bucket(self):
        """Create the rendezvous bucket (public read + create-only for everyone) if nobody has yet."""
        project = self.reg._project()
        body = json.dumps({"name": self.bucket, "location": "US",
                           "iamConfiguration": {"uniformBucketLevelAccess": {"enabled": True}},
                           "lifecycle": {"rule": [{"action": {"type": "Delete"}, "condition": {"age": 30}}]}}).encode()
        st, raw = self._req("POST", "/storage/v1/b?project=" + urllib.parse.quote(project, safe=""), body, "application/json")
        if st not in (200, 409):
            raise RuntimeError("cannot create the rendezvous bucket (HTTP %d) - run deploy.sh once as an owner, or create "
                               "gs://%s with allUsers objectViewer + objectCreator" % (st, self.bucket))
        if st == 409:
            return                                     # someone else already created it
        st, raw = self._req("GET", "/storage/v1/b/%s/iam" % self._b())
        pol = json.loads(raw.decode() or "{}") if st == 200 else {}
        pol.setdefault("bindings", [])
        for role in ("roles/storage.objectViewer", "roles/storage.objectCreator"):
            pol["bindings"].append({"role": role, "members": ["allUsers"]})
        st, raw = self._req("PUT", "/storage/v1/b/%s/iam" % self._b(), json.dumps(pol).encode(), "application/json")
        if st != 200:
            raise RuntimeError("created gs://%s but could not make it shared (HTTP %d, an organisation policy may block "
                               "public access)" % (self.bucket, st))

    def _list(self):
        """-> (status, [object names])"""
        names, tok = [], ""
        for _ in range(10):
            q = "/storage/v1/b/%s/o?prefix=h%%2F&maxResults=1000%s" % (self._b(), "&pageToken=" + urllib.parse.quote(tok, safe="") if tok else "")
            st, raw = self._req("GET", q)
            if st != 200:
                return st, names
            d = json.loads(raw.decode() or "{}")
            names += [i.get("name", "") for i in d.get("items", []) if isinstance(i, dict)]
            tok = d.get("nextPageToken") or ""
            if not tok:
                break
        return 200, names

    def publish(self, host):
        day = time.strftime("%Y%m%d", time.gmtime())
        name = "h/%s/%s" % (host, day)
        ts = int(time.time())
        body = json.dumps({"host": host, "ts": ts, "sig": beacon_sig(self.code, host, ts)}).encode()
        st, raw = self._req("POST", "/upload/storage/v1/b/%s/o?uploadType=media&ifGenerationMatch=0&name=%s" % (
            self._b(), urllib.parse.quote(name, safe="")), body, "application/json")
        if st in (200, 412):                           # 412: today's entry already exists
            return True
        raise RuntimeError("cannot write to the rendezvous bucket (HTTP %d): it needs allUsers objectCreator" % st)

    def read(self, names):
        """Verified {host: ts} from the newest entry of every host."""
        newest = {}
        for n in names:
            parts = n.split("/")
            if len(parts) == 3 and parts[0] == "h" and HOST_RE.match(parts[1]):
                if parts[1] not in newest or parts[2] > newest[parts[1]].split("/")[2]:
                    newest[parts[1]] = n
        out, now = {}, time.time()
        for host, n in list(newest.items())[:60]:
            st, raw = self._req("GET", "/storage/v1/b/%s/o/%s?alt=media" % (self._b(), urllib.parse.quote(n, safe="")))
            if st != 200:
                continue
            try:
                d = json.loads(raw.decode())
                ts = int(d["ts"])
                ok = (d.get("host") == host and isinstance(d.get("sig"), str) and
                      hmac.compare_digest(d["sig"], beacon_sig(self.code, host, ts)))
            except Exception:
                continue
            if ok and now - ts < BEACON_TTL and ts < now + 3600:
                out[host] = ts
        return out

    def run(self):
        rep = {"enabled": bool(self.code), "bucket": self.bucket, "published": "", "seen": [], "added": [], "error": ""}
        if not self.code:
            rep["error"] = "no broadcast code set (PANEL_BROADCAST_CODE)"
            return self._done(rep)
        try:
            me = self.reg.find_self()
            st, names = self._list()
            if st == 404:
                self.ensure_bucket()
                st, names = self._list()
            if st == 403:
                raise RuntimeError("gs://%s exists but is not readable by this service (public access blocked, or the "
                                   "name belongs to someone else)" % self.bucket)
            if st != 200:
                raise RuntimeError("rendezvous bucket answered HTTP %d" % st)
            if me:
                self.publish(me)
                rep["published"] = me
            seen = self.read(names)
            rep["seen"] = sorted(h for h in seen if h != me)
            cand = [h for h in rep["seen"]]
            with ThreadPoolExecutor(max_workers=8) as ex:
                res = dict(zip(cand, ex.map(check_peer, cand)))
            alive = [h for h in cand if res[h]["up"]]
            now = int(time.time())

            def put(sv):
                for h in alive:
                    if h not in sv:
                        info = Where._from_host(h) or {}
                        sv[h] = {"host": h, "region": info.get("region", ""), "service": "", "engine": "", "cred": "",
                                 "ts": now, "first": seen[h], "manual": False, "via": "broadcast"}
                        rep["added"].append(h)
                if not rep["added"]:
                    return False
            self.reg.mutate(put)
        except Exception as e:
            rep["error"] = explain_run_error(e) if isinstance(e, urllib.error.HTTPError) else str(e)
        return self._done(rep)

    def _done(self, rep):
        self.last = rep
        return rep


REGISTRY = Registry(STORE)


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------
PANEL_KEY = os.environ.get("PANEL_KEY", "").strip()
OPEN = not PANEL_KEY          # no key configured = no password: everything is visible and usable
if OPEN:
    PANEL_KEY = secrets.token_urlsafe(18)      # unguessable; only signs sessions, nobody is asked for it
    log("PANEL_KEY not set - the panel is OPEN (no password). Set PANEL_KEY at deploy time to lock it.")
SECRET = hashlib.sha256(b"saeka-panel/v1:" + PANEL_KEY.encode()).digest()
_fails = deque(maxlen=200)
_rl = {}
_rl_lock = threading.Lock()


# --------------------------------------------------------------------------
# Panel-made logins. Random user + password created in the UI become REAL accounts:
#   * SSH / REALITY engines: a locked-down Unix user (shell /bin/false) that Dropbear accepts
#   * every engine with /cert: also accepted by the OpenVPN profile download
# The list lives in the shared bucket (one object per project), and every instance re-applies it
# every few seconds, so a login created on one instance works on all of them and survives restarts.
# Without a bucket it is kept per instance (a local file) - fine with max-instances 1.
# --------------------------------------------------------------------------
XRAY_ENGINES = ("openresty", "haproxy", "caddy", "envoy", "h2o", "traefik")
ACCOUNT_ENGINES = ("ssh", "reality", "ovpn") + XRAY_ENGINES
XRAY_TAG = "@sp.saeka"          # marks the Xray clients the panel manages; deploy-time clients are never touched
TUNNEL_GROUP = "saeka-tunnel"   # OpenSSH engines: Match Group in sshd_config gives these users the forwarding-only profile
MAX_ACCOUNTS = 50
USER_RE = re.compile(r"^[a-z][a-z0-9]{5,15}$")
PW_ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
RESERVED = {"root", "admin", "administrator", "daemon", "bin", "sys", "nobody", "dropbear", "sshd", "www", "panel", "saeka"}


# SHA-512 crypt ($6$) in pure Python (same code as proxies/common/cert_server.py): no openssl/crypt module needed.
_B64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ORDER = ((0, 21, 42), (22, 43, 1), (44, 2, 23), (3, 24, 45), (25, 46, 4), (47, 5, 26), (6, 27, 48),
          (28, 49, 7), (50, 8, 29), (9, 30, 51), (31, 52, 10), (53, 11, 32), (12, 33, 54), (34, 55, 13),
          (56, 14, 35), (15, 36, 57), (37, 58, 16), (59, 17, 38), (18, 39, 60), (40, 61, 19), (62, 20, 41))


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


def _crypt():
    return sha512_crypt


class Accounts:
    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.bucket = os.environ.get("PANEL_ACCOUNTS_BUCKET", "").strip() or store.bucket
        self.obj = os.environ.get("PANEL_ACCOUNTS_OBJECT", "panel/accounts.json")
        self.file = os.environ.get("PANEL_ACCOUNTS_FILE", "/tmp/saeka-panel-accounts.json")
        self.dyn_file = os.environ.get("SAEKA_DYN_USERS", "/tmp/saeka-users.json")
        self.managed_file = os.environ.get("PANEL_MANAGED_FILE", "/tmp/saeka-managed-users.json")
        self.mode = "gcs" if self.bucket else "local"
        self.enabled = ENGINE in ACCOUNT_ENGINES
        self.system = ENGINE in ("ssh", "reality")      # Dropbear Unix users; Xray engines show no SSH, so none are made
        self.dropbear = ENGINE in ("ssh", "reality")
        self.xray_config = XRAY_CONFIG
        self._run = subprocess.run
        self.err = ""
        self.sys_err = ""
        self.synced = 0.0
        self.users = {}

    # ---- storage: GCS object with a generation precondition, or a local file
    def _read(self):
        if self.mode == "gcs":
            url = "%s/storage/v1/b/%s/o/%s?alt=media" % (
                self.store.gcs_base, urllib.parse.quote(self.bucket, safe=""), urllib.parse.quote(self.obj, safe=""))
            try:
                with self.store._gcs_req(url) as r:
                    return json.loads(r.read().decode()), int(r.headers.get("x-goog-generation", "0") or 0)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return {}, 0
                raise
        try:
            with open(self.file, "r", encoding="utf-8") as fh:
                return json.load(fh), 0
        except Exception:
            return {}, 0

    def _write(self, data, gen):
        if self.mode == "gcs":
            url = "%s/upload/storage/v1/b/%s/o?uploadType=media&name=%s&ifGenerationMatch=%d" % (
                self.store.gcs_base, urllib.parse.quote(self.bucket, safe=""), urllib.parse.quote(self.obj, safe=""), gen)
            with self.store._gcs_req(url, json.dumps(data).encode(), "application/json"):
                return
        write_private(self.file, json.dumps(data))

    @staticmethod
    def _norm(d):
        out = {}
        for u, e in ((d or {}).get("users") or {}).items():
            if isinstance(e, dict) and USER_RE.match(str(u)) and isinstance(e.get("pw"), str) and e.get("salt"):
                out[u] = {"pw": e["pw"], "salt": str(e["salt"]), "ts": int(e.get("ts") or 0),
                          "id": str(e.get("id") or uuid.uuid5(uuid.NAMESPACE_DNS, "saeka-panel:%s:%s" % (u, e["salt"])))}
        return {"v": 1, "users": out}

    def mutate(self, fn):
        with self.lock:
            for _ in range(8):
                raw, gen = self._read()
                doc = self._norm(raw)
                if fn(doc["users"]) is False:
                    return doc
                try:
                    self._write(doc, gen)
                    return doc
                except urllib.error.HTTPError as e:
                    if e.code != 412:
                        raise
            raise RuntimeError("could not save the logins (kept losing a race with another instance)")

    # ---- public operations
    def create(self, count=1):
        if not self.enabled:
            raise ValueError("this server type has no tunnel logins")
        made = []

        def add(users):
            if len(users) + count > MAX_ACCOUNTS:
                raise ValueError("limit reached (%d logins) - delete some first" % MAX_ACCOUNTS)
            taken = {u["user"] for u in ssh_users()}
            for _ in range(count):
                for _try in range(20):
                    name = secrets.choice("abcdefghjkmnpqrstuvwxyz") + "".join(
                        secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(7))
                    if name not in users and name not in taken and name not in RESERVED and not self._system_has(name):
                        break
                else:
                    raise RuntimeError("could not find a free username")
                pw = "".join(secrets.choice(PW_ALPHABET) for _ in range(12))
                users[name] = {"pw": pw, "salt": secrets.token_hex(6), "ts": int(time.time()), "id": str(uuid.uuid4())}
                made.append(name)
        doc = self.mutate(add)
        self.apply(doc["users"])
        return [{"user": n, "password": doc["users"][n]["pw"], "uuid": doc["users"][n]["id"]} for n in made if n in doc["users"]]

    def delete(self, name):
        if not USER_RE.match(name or ""):
            raise ValueError("not a panel-made login")
        found = []

        def rm(users):
            if name not in users:
                return False
            del users[name]
            found.append(name)
        doc = self.mutate(rm)
        if not found:
            raise ValueError("no such login")
        ENFORCER.forget(name)
        self.apply(doc["users"])

    def listing(self):
        with self.lock:
            try:
                doc = self._norm(self._read()[0])
                self.err = ""
            except Exception as e:
                self.err = explain_gcs_error(e)
                doc = {"users": self.users}
        users = [{"user": n, "password": e["pw"], "uuid": e["id"], "ts": e["ts"], "live": ENFORCER.info(n)}
                 for n, e in sorted(doc["users"].items(), key=lambda kv: kv[1]["ts"])]
        if ENGINE == "ovpn":
            note = "One login = one username + password. It unlocks the OpenVPN profile (/cert) and is the same login you use on every OpenVPN link."
        elif self._xray_present():
            note = "One login = one UUID (VLESS / VMess) + one password (Trojan / Shadowsocks). " \
                   "One login works for one device at a time" + (
                       "; every server in the project picks it up within seconds." if self.mode == "gcs" else ".")
        elif self.mode == "gcs":
            note = "Shared by every server in this project; a new login can take a few seconds to reach all instances."
        else:
            note = "Stored on this instance only (no storage bucket) - keep max-instances at 1 for these to be reliable."
        if ovpn_on() and ENGINE != "ovpn":
            note += " The same username and password also open the OpenVPN profile (/cert)."
        return {"enabled": self.enabled, "mode": self.mode, "users": users, "max": MAX_ACCOUNTS, "note": note,
                "features": {"xray": self._xray_present(), "ssh": ENGINE in ("ssh", "reality"), "ovpn": ovpn_on(),
                             "ovpn_vm": ovpn_vm() if ovpn_on() else ""},
                "lock": ENFORCER.status() if self._xray_present() else {"on": False},
                "random_only": os.environ.get("PANEL_RANDOM_ONLY", "") == "1",
                "error": self.err or self.sys_err}

    # ---- apply to this machine
    def _system_has(self, name):
        if not self.system:
            return False
        import pwd
        try:
            pwd.getpwnam(name)
            return True
        except KeyError:
            return False

    def _managed(self):
        try:
            with open(self.managed_file, "r", encoding="utf-8") as fh:
                return set(json.load(fh))
        except Exception:
            return set()

    @staticmethod
    def _shadow_hash(name):
        try:
            with open("/etc/shadow", "r", encoding="utf-8") as fh:
                for line in fh:
                    f = line.split(":")
                    if f and f[0] == name and len(f) > 1:
                        return f[1]
        except OSError:
            pass
        return None

    def _xray_present(self):
        return ENGINE in XRAY_ENGINES and os.path.exists(self.xray_config)

    def apply_xray(self, users, restart=True):
        """Make Xray's clients match the panel-made logins. Deploy-time clients are left alone unless
        PANEL_RANDOM_ONLY=1 (then only panel-made, random logins can connect). Adding/removing a login is done
        live through Xray's API, so nobody's connection drops; a restart is only the fallback.
        Returns True if the config file changed."""
        with open(self.xray_config, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        old_managed, other_changed, add_ibs = set(), False, []
        random_only = os.environ.get("PANEL_RANDOM_ONLY", "") == "1"
        for ib in cfg.get("inbounds", []):
            proto = ib.get("protocol")
            if proto not in ("vless", "vmess", "trojan", "shadowsocks"):
                continue
            st = ib.setdefault("settings", {})
            cur = st.get("clients") or []
            old_managed |= {c.get("email") for c in cur if str(c.get("email", "")).endswith(XRAY_TAG)}
            keep = [c for c in cur if not str(c.get("email", "")).endswith(XRAY_TAG)]
            method = next((c.get("method") for c in keep if c.get("method")), "aes-256-gcm")
            if random_only and keep:
                keep, other_changed = [], True
            mine = []
            for n, e in users.items():
                tag = n + XRAY_TAG
                if proto == "vless":
                    mine.append({"id": e["id"], "email": tag})
                elif proto == "vmess":
                    mine.append({"id": e["id"], "alterId": 0, "email": tag})
                elif proto == "trojan":
                    mine.append({"password": e["pw"], "email": tag})
                else:
                    mine.append({"password": e["pw"], "method": method, "email": tag})
            st["clients"] = keep + mine
            add_ibs.append((ib, proto, mine))
        new = json.dumps(cfg, indent=2)
        try:
            with open(self.xray_config, "r", encoding="utf-8") as fh:
                if json.loads(fh.read()) == cfg:
                    return False
        except (OSError, ValueError):
            pass
        write_private(self.xray_config, new, mode=0o644)
        if not restart:
            return True
        new_managed = {n + XRAY_TAG for n in users}
        if not other_changed and XRAYAPI.present() and XRAYAPI.up():
            try:
                for email in sorted(old_managed - new_managed):
                    for ib, _, _ in add_ibs:
                        try:
                            XRAYAPI.remove_user(ib["tag"], email)
                        except Exception:
                            pass                      # already gone from that inbound
                for email in sorted(new_managed - old_managed):
                    frag = []
                    for ib, proto, mine in add_ibs:
                        c = [x for x in mine if x["email"] == email]
                        settings = {"clients": c}
                        if proto == "vless":
                            settings["decryption"] = "none"
                        frag.append({"tag": ib["tag"], "protocol": proto, "settings": settings})
                    XRAYAPI.add_users(frag)
                return True
            except Exception as e:
                log("live user update failed (%s) - reloading Xray instead" % e)
        self.restart_xray()
        return True

    def restart_xray(self):
        """Stop Xray; the container's entrypoint loop starts it again within a couple of seconds with the new file."""
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as fh:
                    argv = fh.read().split(b"\0")
                if len(argv) > 2 and os.path.basename(argv[0].decode()) == "xray" and argv[1] == b"run":
                    os.kill(int(pid), signal.SIGTERM)
            except (OSError, ValueError):
                continue

    def apply(self, users, restart=True):
        """Make this machine match `users`: dynamic-users file for /cert, Unix accounts for SSH, clients for Xray."""
        crypt = _crypt()
        hashes = {n: crypt(e["pw"].encode(), "$6$" + e["salt"]) for n, e in users.items()}
        write_private(self.dyn_file, json.dumps(hashes))
        self.users = users
        err = []
        if self._xray_present():
            try:
                self.apply_xray(users, restart)
            except Exception as e:
                err.append("xray: %s" % e)
        if self.system:
            try:
                self.apply_ssh(hashes)
            except subprocess.CalledProcessError as e:
                err.append("%s: %s" % (e.cmd[0], (e.stderr or b"").decode("utf-8", "replace").strip()[:160]))
            except Exception as e:
                err.append(str(e))
        self.sys_err = "; ".join(err)

    def apply_ssh(self, hashes):
        if os.geteuid() != 0 or not shutil.which("useradd"):
            raise RuntimeError("the panel is not root here or useradd is missing - SSH logins cannot be created on this instance")
        managed = self._managed()
        shell = "/bin/false" if self.dropbear else "/usr/sbin/nologin"
        group = ["-g", TUNNEL_GROUP] if (not self.dropbear and self._group_exists(TUNNEL_GROUP)) else ["-N"]
        problems = []
        for n, h in hashes.items():
            if self._system_has(n):
                if n not in managed:
                    problems.append("%s already exists as a system user" % n)
                    continue
                if self._shadow_hash(n) != h:
                    self._run(["usermod", "-p", h, n], check=True, capture_output=True, timeout=10)
            else:
                self._run(["useradd", "-M"] + group + ["-s", shell, "-d", "/nonexistent", "-p", h, n],
                          check=True, capture_output=True, timeout=10)
            managed.add(n)
        for n in sorted(managed - set(hashes)):
            if self._system_has(n):
                self._run(["userdel", n], capture_output=True, timeout=10)
            managed.discard(n)
        write_private(self.managed_file, json.dumps(sorted(managed)))
        if problems:
            raise RuntimeError("; ".join(problems))

    @staticmethod
    def _group_exists(name):
        import grp
        try:
            grp.getgrnam(name)
            return True
        except KeyError:
            return False

    def sync(self, restart=True):
        """Pull the shared list and apply it (every few seconds). Never raises."""
        try:
            with self.lock:
                doc = self._norm(self._read()[0])
            self.apply(doc["users"], restart)
            self.err = ""
        except Exception as e:
            self.err = explain_gcs_error(e)
        self.synced = time.time()


# --------------------------------------------------------------------------
# Live Xray control (no restarts) + "one login = one device".
#
# Xray runs with its gRPC API on 127.0.0.1:10085 (never routed from outside). The panel uses the
# `xray api` CLI to add/remove users live and to read which client IPs each panel-made login is
# connected from. First device to connect owns the login; any other IP using the same login gets a
# routing rule (user + source IP -> blackhole), so it has no connectivity while the owner keeps going.
# When the owner has been gone for LOCK_GRACE seconds the lock is released and the next one wins.
# Only public client IPs are judged: proxies (127.x / 169.254.x) are never blocked.
# --------------------------------------------------------------------------
LOCK_GRACE = int(os.environ.get("PANEL_LOCK_GRACE", "45"))
LOCK_ON = os.environ.get("PANEL_LOCK", "1") != "0"


class XrayAPI:
    def __init__(self):
        self.addr = os.environ.get("XRAY_API", "127.0.0.1:10085")
        self.bin = os.environ.get("XRAY_BIN") or shutil.which("xray") or "/usr/local/bin/xray"

    def present(self):
        return os.path.exists(self.bin)

    def run(self, args, timeout=5):
        cmd = [self.bin, "api"] + list(args)
        env = dict(os.environ)
        env.setdefault("XRAY_LOCATION_ASSET", os.environ.get("XRAY_LOCATION_ASSET", "/usr/local/share/xray"))
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
        out = r.stdout.decode("utf-8", "replace")
        if r.returncode != 0 or "failed to dial" in out:
            raise RuntimeError((out + r.stderr.decode("utf-8", "replace")).strip()[:200] or "xray api failed")
        return out

    def up(self):
        try:
            self.run(["lsi", "--server=" + self.addr], 3)
            return True
        except Exception:
            return False

    def _tmp(self, obj):
        import tempfile
        fd, path = tempfile.mkstemp(suffix=".json", prefix="spx-")
        with os.fdopen(fd, "w") as fh:
            json.dump(obj, fh)
        return path

    def add_users(self, inbounds):
        """inbounds: [{tag, protocol, settings:{clients:[...]}}]"""
        for ib in inbounds:                       # adu parses a full inbound: it insists on a listen/port, then ignores them
            ib.setdefault("listen", "127.0.0.1")
            ib.setdefault("port", 1)
        path = self._tmp({"inbounds": inbounds})
        try:
            out = self.run(["adu", "--server=" + self.addr, path])
        finally:
            os.unlink(path)
        # `xray api adu` exits 0 even when it failed, so the real answer is in its text
        m = re.search(r"Added (\d+) user", out)
        want = sum(len((ib.get("settings") or {}).get("clients") or []) for ib in inbounds)
        if not m or int(m.group(1)) < want:
            raise RuntimeError("Xray took %s of %d users: %s" % (m.group(1) if m else 0, want, out.strip()[-160:]))

    def remove_user(self, tag, email):
        self.run(["rmu", "--server=" + self.addr, "-tag=" + tag, email])

    def online(self):
        """{email: {ip: lastSeen}}"""
        d = json.loads(self.run(["statsonlineiplist", "--server=" + self.addr, "-all"]) or "{}")
        out = {}
        for u in d.get("users", []) or []:
            out[u.get("email", "")] = {i.get("ip"): int(i.get("lastSeen", 0)) for i in (u.get("ips") or []) if i.get("ip")}
        return out

    def rules(self):
        d = json.loads(self.run(["lsrules", "--server=" + self.addr]) or "{}")
        return {r.get("ruleTag") for r in d.get("rules", []) if r.get("ruleTag")}

    def block(self, tag, email, ip):
        path = self._tmp({"routing": {"rules": [{"ruleTag": tag, "type": "field", "user": [email],
                                                  "source": [ip], "outboundTag": "block"}]}})
        try:
            self.run(["adrules", "--server=" + self.addr, "-append", path])   # -append: never replace the api rule
        finally:
            os.unlink(path)

    def unblock(self, tag):
        self.run(["rmrules", "--server=" + self.addr, tag])


XRAYAPI = XrayAPI()


def mask_ip(ip):
    if ":" in ip:
        return ":".join(ip.split(":")[:2]) + ":*"
    p = ip.split(".")
    return ".".join(p[:2]) + ".*.*" if len(p) == 4 else ip


class Enforcer:
    def __init__(self, accounts, api):
        self.accounts, self.api = accounts, api
        self.lock = threading.RLock()
        self.st = {}                 # login -> state
        self.ok = None               # Xray API reachable?
        self.seen_ip = False         # have we ever seen a client IP (proves real IPs reach Xray)?
        self.rule_sync = 0.0
        self.err = ""
        self.file = os.environ.get("PANEL_LOCK_FILE", "/tmp/saeka-lock.json")
        self._load()

    def _load(self):
        """The panel can restart while Xray keeps running: remember who owns which login."""
        try:
            with open(self.file, "r", encoding="utf-8") as fh:
                for n, s in json.load(fh).items():
                    if isinstance(s, dict) and "owner" in s:
                        self.st[n] = {"owner": s.get("owner"), "since": s.get("since", 0), "last": s.get("last", 0),
                                      "seen": s.get("seen", {}), "blocked": s.get("blocked", {}), "rejected": s.get("rejected", 0)}
        except Exception:
            pass

    def _save(self):
        try:
            write_private(self.file, json.dumps(self.st))
        except Exception:
            pass

    @property
    def enabled(self):
        return LOCK_ON and ENGINE in XRAY_ENGINES and self.api.present()

    @staticmethod
    def ip_ok(ip):
        return is_public_ip(ip) or os.environ.get("PANEL_LOCK_PRIVATE") == "1"

    def _s(self, name):
        return self.st.setdefault(name, {"owner": None, "since": 0, "last": 0, "seen": {}, "blocked": {}, "rejected": 0})

    def tick(self, now=None):
        """One pass. Returns the list of (action, login, ip) it took (used by the tests)."""
        now = now or time.time()
        acts = []
        if not self.enabled:
            return acts
        names = set(self.accounts.users)
        try:
            online = self.api.online()
            self.ok, self.err = True, ""
        except Exception as e:
            self.ok, self.err = False, str(e)[:120]
            return acts
        with self.lock:
            for gone in [n for n in self.st if n not in names]:          # login deleted: drop its rules
                for ip in list(self.st[gone]["blocked"]):
                    self._unblock(gone, ip, acts)
                del self.st[gone]
            for name in names:
                s = self._s(name)
                ips = {ip: ts for ip, ts in online.get(name + XRAY_TAG, {}).items() if self.ip_ok(ip) and now - ts < 180}
                if ips:
                    self.seen_ip = True
                for ip in ips:
                    s["seen"].setdefault(ip, now)
                if s["owner"] and s["owner"] in ips:
                    s["last"] = now
                if s["owner"] and now - s["last"] > LOCK_GRACE:           # owner gone: release the lock
                    acts.append(("release", name, s["owner"]))
                    for ip in list(s["blocked"]):
                        self._unblock(name, ip, acts)
                    s["owner"], s["seen"] = None, {ip: now for ip in ips}
                if not s["owner"] and ips:
                    s["owner"] = min(ips, key=lambda i: s["seen"].get(i, now))
                    s["since"], s["last"] = now, now
                    acts.append(("owner", name, s["owner"]))
                for ip in ips:
                    if ip != s["owner"] and ip not in s["blocked"]:
                        try:
                            self.api.block(self._tag(name, ip), name + XRAY_TAG, ip)
                            s["blocked"][ip] = now
                            s["rejected"] += 1
                            acts.append(("block", name, ip))
                        except Exception as e:
                            self.err = "block failed: %s" % str(e)[:100]
            if now - self.rule_sync > 20:                                  # Xray restarted? put the rules back
                self.rule_sync = now
                try:
                    have = self.api.rules()
                    want = {self._tag(n, ip): (n, ip) for n, s in self.st.items() for ip in s["blocked"]}
                    for tag, (n, ip) in want.items():
                        if tag not in have:
                            self.api.block(tag, n + XRAY_TAG, ip)
                            acts.append(("restore", n, ip))
                    for tag in have:                                       # rules nobody owns any more (panel restarted)
                        if tag.startswith("sp-lock-") and tag not in want:
                            self.api.unblock(tag)
                            acts.append(("orphan", tag, ""))
                except Exception:
                    pass
            if acts:
                self._save()
        return acts

    @staticmethod
    def _tag(name, ip):
        return "sp-lock-%s-%s" % (name, ip)

    def _unblock(self, name, ip, acts):
        try:
            self.api.unblock(self._tag(name, ip))
        except Exception:
            pass
        self.st[name]["blocked"].pop(ip, None)
        acts.append(("unblock", name, ip))

    def forget(self, name):
        with self.lock:
            s = self.st.pop(name, None)
        for ip in (s or {}).get("blocked", {}):
            try:
                self.api.unblock(self._tag(name, ip))
            except Exception:
                pass

    def info(self, name):
        with self.lock:
            s = self.st.get(name)
        if not self.enabled or not s or not s["owner"]:
            return {"state": "idle", "rejected": (s or {}).get("rejected", 0)}
        return {"state": "guarded" if s["blocked"] else "active", "ip": mask_ip(s["owner"]), "since": int(s["since"]),
                "blocked": [mask_ip(i) for i in s["blocked"]], "rejected": s["rejected"]}

    def status(self):
        return {"on": self.enabled, "api": bool(self.ok), "seen_ip": self.seen_ip, "grace": LOCK_GRACE, "error": self.err}


def write_private(path, text, mode=0o600):
    tmp = "%s.%d.%s.tmp" % (path, os.getpid(), secrets.token_hex(3))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


ACCOUNTS = Accounts(STORE)
ENFORCER = Enforcer(ACCOUNTS, XRAYAPI)


def make_session():
    exp = str(int(time.time()) + SESSION_TTL)
    return exp + "." + hmac.new(SECRET, exp.encode(), hashlib.sha256).hexdigest()


def valid_session(tok):
    try:
        exp, sig = tok.split(".", 1)
        good = hmac.new(SECRET, exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except Exception:
        return False


def allow(key, limit, per):
    now = time.time()
    with _rl_lock:
        q = [t for t in _rl.get(key, []) if now - t < per]
        if len(q) >= limit:
            _rl[key] = q
            return False
        q.append(now)
        _rl[key] = q
        if len(_rl) > 5000:
            for k in [k for k, v in _rl.items() if not v or now - v[-1] > 600]:
                _rl.pop(k, None)
        return True


# --------------------------------------------------------------------------
# http
# --------------------------------------------------------------------------
def load_index():
    try:
        with open(INDEX_FILE, "rb") as fh:
            raw = fh.read()
    except OSError:
        raw = b"<!doctype html><title>Panel</title><p>panel/index.html is missing from this image."
    return raw, gzip.compress(raw, 9)


INDEX_RAW, INDEX_GZ = load_index()
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src data:; "
       "img-src 'self' data: https://flagcdn.com; connect-src 'self' wss: ws:; base-uri 'none'; "
       "form-action 'none'; frame-ancestors 'none'")
SEC = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
       "X-Frame-Options": "DENY", "Cross-Origin-Opener-Policy": "same-origin"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20
    server_version = "panel"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    # ---- helpers
    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in SEC.items():
            self.send_header(k, v)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, obj, extra=None):
        self._send(code, json.dumps(obj, separators=(",", ":")).encode(), "application/json; charset=utf-8", extra)

    def _ip(self):
        xff = (self.headers.get("X-Panel-Xff") or "") + "," + (self.headers.get("X-Forwarded-For") or "")
        for part in xff.split(","):
            part = part.strip()
            if is_public_ip(part):
                return part
        return self.client_address[0]

    def _host(self):
        return (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0].strip()

    def _authed(self):
        if OPEN:
            return True
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sp_s":
                return valid_session(v)
        return False

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > 4096:
            return None
        raw = self.rfile.read(n) if n else b"{}"
        try:
            d = json.loads(raw.decode() or "{}")
            return d if isinstance(d, dict) else None
        except Exception:
            return None

    def _route(self):
        p = urllib.parse.urlsplit(self.path).path
        if p == LEGACY_BASE or p.startswith(LEGACY_BASE + "/"):
            p = p[len(LEGACY_BASE):] or "/"
        p = p.rstrip("/") or "/"
        if p in ("/", "/health") or p.startswith("/api/"):
            return p
        return None

    # ---- verbs
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        r = self._route()
        if r is None:
            return self._send(404, b"404 Not Found", "text/plain; charset=utf-8")
        if r == "/health":
            return self._send(200, b"OK", "text/plain; charset=utf-8")
        if r == "/":
            ae = self.headers.get("Accept-Encoding", "")
            if "gzip" in ae:
                return self._send(200, INDEX_GZ, "text/html; charset=utf-8",
                                  {"Content-Encoding": "gzip", "Vary": "Accept-Encoding", "Content-Security-Policy": CSP})
            return self._send(200, INDEX_RAW, "text/html; charset=utf-8", {"Content-Security-Policy": CSP})
        if r == "/api/health":
            return self._json(200, {"ok": True, "panel": "saeka", "up": int(time.time() - STARTED)})
        if r == "/api/public":
            REGISTRY.note_host(self._host())
            return self._json(200, self._public())
        if r == "/api/server":
            if not self._authed():
                return self._json(401, {"ok": False, "error": "locked"})
            return self._json(200, self._full())
        if r == "/api/servers":
            if not self._authed():
                return self._json(401, {"ok": False, "error": "locked"})
            if not allow(("srv", self._ip()), 30, 60):
                return self._json(429, {"ok": False})
            REGISTRY.note_host(self._host())
            try:
                return self._json(200, dict(REGISTRY.listing(), ok=True))
            except Exception as e:
                return self._json(500, {"ok": False, "error": explain_gcs_error(e)})
        self._json(404, {"ok": False})

    def do_POST(self):
        r = self._route()
        if r is None:
            return self._json(404, {"ok": False})
        if self.headers.get("X-Panel") != "1":
            return self._json(403, {"ok": False})
        body = self._body()
        if body is None:
            return self._json(400, {"ok": False})
        ip = self._ip()
        if r == "/api/pulse":
            if not allow(("pulse", ip), 120, 60):
                return self._json(429, {"ok": False})
            vid = str(body.get("vid", ""))
            if not re.fullmatch(r"[a-f0-9]{12,32}", vid):
                return self._json(400, {"ok": False})
            authed = self._authed()
            REGISTRY.note_host(self._host())
            geo = GEO.lookup(ip, block=bool(body.get("nv")))
            STORE.pulse(vid, ip, bool(body.get("nv")), geo)
            return self._json(200, self._public(authed))
        if r == "/api/login":
            if OPEN:
                return self._json(200, {"ok": True, "open": True})
            now = time.time()
            recent = [t for t in _fails if now - t < 60]
            if len(recent) >= 40 or not allow(("login", ip), 6, 60):
                return self._json(429, {"ok": False, "error": "slow down"}, {"Retry-After": "30"})
            key = str(body.get("key", ""))
            if hmac.compare_digest(hashlib.sha256(key.encode()).digest(),
                                   hashlib.sha256(PANEL_KEY.encode()).digest()):
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "https") == "https" else ""
                cookie = "sp_s=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d%s" % (
                    make_session(), SESSION_TTL, secure)
                return self._json(200, {"ok": True}, {"Set-Cookie": cookie})
            _fails.append(now)
            time.sleep(0.6)
            return self._json(401, {"ok": False, "error": "wrong key"})
        if r == "/api/servers/discover":
            if not self._authed():
                return self._json(401, {"ok": False, "error": "locked"})
            if not allow(("disc", ip), 6, 60):
                return self._json(429, {"ok": False, "error": "slow down"})
            REGISTRY.note_host(self._host())
            rep = REGISTRY.discover()
            try:
                return self._json(200, dict(REGISTRY.listing(), ok=True, discover=rep))
            except Exception as e:
                return self._json(500, {"ok": False, "error": explain_gcs_error(e), "discover": rep})
        if r in ("/api/servers/add", "/api/servers/forget"):
            if not self._authed():
                return self._json(401, {"ok": False, "error": "locked"})
            if not allow(("srv", ip), 30, 60):
                return self._json(429, {"ok": False})
            REGISTRY.note_host(self._host())
            try:
                (REGISTRY.add if r.endswith("add") else REGISTRY.forget)(str(body.get("host", "")))
            except ValueError as e:
                return self._json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                return self._json(500, {"ok": False, "error": explain_gcs_error(e)})
            return self._json(200, dict(REGISTRY.listing(), ok=True))
        if r in ("/api/accounts/create", "/api/accounts/delete"):
            if not self._authed():
                return self._json(401, {"ok": False, "error": "locked"})
            if not allow(("acct", ip), 12, 60):
                return self._json(429, {"ok": False, "error": "slow down"})
            try:
                if r.endswith("create"):
                    made = ACCOUNTS.create(max(1, min(int(body.get("count", 1) or 1), 5)))
                    return self._json(200, dict(ACCOUNTS.listing(), ok=True, created=made))
                ACCOUNTS.delete(str(body.get("user", "")))
                return self._json(200, dict(ACCOUNTS.listing(), ok=True))
            except (ValueError, TypeError) as e:
                return self._json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                return self._json(500, {"ok": False, "error": explain_gcs_error(e)})
        if r == "/api/logout":
            return self._json(200, {"ok": True}, {
                "Set-Cookie": "sp_s=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"})
        self._json(404, {"ok": False})

    # ---- payloads
    def _server_block(self, full):
        info, provider = WHERE.get(self._host())
        s = dict(info) if info else {"region": "unknown", "city": "Unknown", "country": "", "cc": "",
                                     "flag": flag(""), "lat": None, "lon": None, "source": "none"}
        s["provider"] = provider
        s["host"] = self._host()
        if REGISTRY.self_host:
            s["url"] = "https://" + REGISTRY.self_host
        if full:
            s.update(service=os.environ.get("K_SERVICE"), revision=os.environ.get("K_REVISION"),
                     engine=ENGINE, ads_mode=os.environ.get("ADS_MODE", ""), node=STORE.iid,
                     uptime_s=int(time.time() - STARTED),
                     store_error=STORE.err)    # authed only: names what GCS refused
            cdn = os.environ.get("PANEL_CDN_HOST", "").strip().lower()
            if re.fullmatch(r"[a-z0-9.-]{3,253}", cdn):
                s["cdn"] = {"host": cdn, "ip": os.environ.get("PANEL_CDN_IP", "").strip()}
        return s

    def _public(self, authed=None):
        authed = self._authed() if authed is None else authed
        d = {"ok": True, "authed": authed, "open": OPEN, "now": int(time.time() * 1000),
             "server": self._server_block(False), "stats": STORE.snapshot(with_people=authed)}
        return d

    def _full(self):
        try:
            eps, mtime = load_endpoints()
            err = ""
        except Exception as e:
            eps, mtime, err = [], None, "%s: %s" % (type(e).__name__, e)
        probe_all(eps)
        d = self._public(True)
        d["server"] = self._server_block(True)
        d["endpoints"] = eps
        d["ssh_users"] = ssh_users()
        d["accounts"] = ACCOUNTS.listing()
        d["config"] = {"path": XRAY_CONFIG, "mtime": mtime, "error": err, "count": len(eps),
                       "standalone": mtime is None and bool(eps),
                       "up": sum(1 for e in eps if e.get("up")),
                       "supported": sum(1 for e in eps if e.get("supported", True))}
        return d


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def flusher():
    last = 0.0
    while True:
        time.sleep(2)
        try:
            if time.time() < STORE.retry_at:
                continue
            if STORE.dirty or time.time() - last > 20:
                STORE.flush()
                last = time.time()
        except Exception as e:     # never let this thread die
            log("flusher:", e)


def warmup():
    try:
        WHERE.get()
        load_endpoints()
    except Exception as e:
        log("warmup:", e)
    beat(first=True)


def auto_discover():
    """On startup and every BEACON_EVERY seconds: learn the real URL, register the project's sibling panels and
    publish / read the cross-project broadcast. Never raises."""
    first = True
    while True:
        try:
            if DISCOVER_ON and (os.environ.get("K_SERVICE") or REGISTRY.beacon.code):
                rep = REGISTRY.discover()
                b = rep.get("broadcast") or {}
                if first or rep["added"]:
                    log("discovery: own url %s | project: %d service(s), %d panel(s) | broadcast: %s%s | %d new" % (
                        rep["own"] or "?", rep["scanned"], len(rep["found"]),
                        ("published " + b["published"]) if b.get("published") else "not published",
                        (", " + str(len(b.get("seen", []))) + " seen") if b.get("seen") else "", len(rep["added"])))
                    if rep["error"]:
                        log("discovery:", rep["error"])
        except Exception as e:
            log("discovery:", e)
        first = False
        time.sleep(BEACON_EVERY)


def lock_loop():
    while True:
        try:
            ENFORCER.tick()
        except Exception as e:
            log("lock:", e)
        time.sleep(2 if ENFORCER.enabled else 30)


def accounts_loop():
    while True:
        if ACCOUNTS.enabled:
            ACCOUNTS.sync()
        time.sleep(4 if ACCOUNTS.enabled else 3600)


def beat(first=False):
    """Register this service in the shared registry (creates it if nobody has yet)."""
    try:
        if REGISTRY.heartbeat(force=True):
            if first:
                log("registered in the server registry as %s (%s)" % (REGISTRY.self_host, REGISTRY.mode))
        elif first:
            log("registry: own URL not known yet - will register on the first panel visit")
    except Exception as e:
        log("registry:", e)


def registry_loop():
    while True:
        time.sleep(REG_BEAT)
        beat()


def apply_once():
    """Entrypoint hook (before Xray / the SSH gateway start): bring this instance's logins up to date, then exit."""
    if ACCOUNTS.enabled:
        ACCOUNTS.sync(restart=False)
        log("logins applied%s" % (" (%s)" % ACCOUNTS.sys_err if ACCOUNTS.sys_err else ""))
    return 0


def main():
    if "--apply-once" in sys.argv:
        sys.exit(apply_once())
    srv = Server((BIND, PORT), Handler)

    def stop(*_):
        log("shutting down, flushing counters")
        try:
            STORE.flush()
        finally:
            os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=flusher, daemon=True).start()
    threading.Thread(target=warmup, daemon=True).start()
    threading.Thread(target=registry_loop, daemon=True).start()
    threading.Thread(target=auto_discover, daemon=True).start()
    threading.Thread(target=accounts_loop, daemon=True).start()
    threading.Thread(target=lock_loop, daemon=True).start()
    log("listening on %s:%d  engine=%s  store=%s  index=%d bytes" % (
        BIND, PORT, ENGINE, STORE.mode, len(INDEX_RAW)))
    srv.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
