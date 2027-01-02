"""Doctor Fix Pro course certificates: verification only.

One Vercel Python function, standard library only, no dependencies.

  GET  /api/certificate?number=DFP-...   one lookup, for the verification page.
  GET  /api/certificate                  the whole registry (count only).

Issuing moved: a certificate can only be created by POST /api/exam/submit,
which scores the student's answers on the server against a key that never
leaves the private data repository. This endpoint has no way to create one, and
its POST returns 405.

A number carries a check character (DFP-2027-1A2B3C4D-K), so the number space
cannot be walked: a number that does not check out is answered exactly like one
that does not exist.

The registry lives in the private data repository, not in the public one.
Environment:
  STORE_TOKEN   fine-grained token, contents read/write on STORE_REPO
  STORE_REPO    default elfaresgsm/doctorfix-notify-data (private)
"""

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler

STORE_TOKEN = os.environ.get("STORE_TOKEN", "")
STORE_REPO = os.environ.get("STORE_REPO", "elfaresgsm/doctorfix-notify-data")
GH = os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/")
REGISTRY = "certificates.json"

ALLOWED_ORIGINS = (
    "https://doctorfixpro.vercel.app",
    "https://elfaresgsm.github.io",
    "http://localhost:8899",
    "http://127.0.0.1:8899",
)

LOOKUP_PER_MINUTE = 60
LOOKUP_PER_HOUR = 600
BLOCK_SECONDS = 900

B36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_HITS = {}
_BLOCKS = {"until": {}, "read_at": 0.0}


def check_char(payload):
    return B36[zlib.crc32(payload.encode()) % 36]


def number_ok(value):
    """Structure plus check character."""
    parts = str(value or "").upper().split("-")
    if len(parts) != 4 or parts[0] != "DFP":
        return False
    year, body, chk = parts[1], parts[2], parts[3]
    if len(year) != 4 or not year.isdigit():
        return False
    if len(body) != 8 or any(c not in "0123456789ABCDEF" for c in body):
        return False
    return chk == check_char(year + body)


def client_ip(headers, fallback=""):
    """The address the platform saw. Never the caller's own X-Forwarded-For."""
    real = (headers.get("x-real-ip") or "").strip()
    if real:
        return real
    vercel = (headers.get("x-vercel-forwarded-for") or "").strip()
    if vercel:
        return vercel.split(",")[0].strip()
    chain = [p.strip() for p in (headers.get("x-forwarded-for") or "").split(",") if p.strip()]
    if chain:
        return chain[-1]
    return fallback or "0.0.0.0"


def ip_hash(ip):
    import hashlib

    return hashlib.sha256(("dfp-notify:" + (ip or "")).encode()).hexdigest()[:16]


def store_headers():
    return {"Authorization": "Bearer " + STORE_TOKEN, "Accept": "application/vnd.github+json",
            "User-Agent": "doctorfix-certificate/1.0"}


def read_registry():
    if not STORE_TOKEN:
        raise RuntimeError("STORE_TOKEN is not set")
    url = "%s/repos/%s/contents/%s" % (GH, STORE_REPO, REGISTRY)
    req = urllib.request.Request(url, headers=store_headers())
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            payload = json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return {"certificates": []}
        raise
    # Above 1 MB the contents API answers {"encoding": "none"} with no content.
    # Reading that as an empty registry would tell every holder their number is
    # not ours, so it raises instead and the page shows "service unavailable".
    if payload.get("encoding") == "none" or not payload.get("content"):
        if int(payload.get("size") or 0) > 0:
            raise RuntimeError("the registry is too large to read safely")
        return {"certificates": []}
    raw = base64.b64decode(payload.get("content", "")).decode() or "{}"
    return json.loads(raw)


def write_blocks(until):
    """Persist the block list so every instance honours it. Rare: only on abuse."""
    if not STORE_TOKEN:
        return
    url = "%s/repos/%s/contents/%s" % (GH, STORE_REPO, "rate_limits.json")
    sha = None
    try:
        req = urllib.request.Request(url, headers=store_headers())
        with urllib.request.urlopen(req, timeout=10) as res:
            payload = json.loads(res.read() or b"{}")
        sha = payload.get("sha")
    except urllib.error.HTTPError:
        pass
    body = {"message": "lookup rate limit", "branch": "main",
            "content": base64.b64encode(json.dumps({"blocks": until}, sort_keys=True).encode()).decode()}
    if sha:
        body["sha"] = sha
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="PUT",
                                 headers=dict(store_headers(), **{"Content-Type": "application/json"}))
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            res.read()
    except Exception:  # noqa: BLE001 - the in-memory limit still stands
        pass


def load_blocks():
    now = time.time()
    if now - _BLOCKS["read_at"] < 60:
        return _BLOCKS["until"]
    until = dict(_BLOCKS["until"])
    if STORE_TOKEN:
        url = "%s/repos/%s/contents/%s" % (GH, STORE_REPO, "rate_limits.json")
        try:
            req = urllib.request.Request(url, headers=store_headers())
            with urllib.request.urlopen(req, timeout=5) as res:
                payload = json.loads(res.read() or b"{}")
            raw = base64.b64decode(payload.get("content", "")).decode() or "{}"
            stored = json.loads(raw).get("blocks") or {}
            for who, exp in stored.items():
                if float(exp) > now:
                    until[who] = float(exp)
        except Exception:  # noqa: BLE001
            pass
    _BLOCKS["until"] = until
    _BLOCKS["read_at"] = now
    return until


def limited(ip):
    """Per-address lookups: a burst limit in memory, a block that spreads."""
    now = time.time()
    who = ip_hash(ip)
    if load_blocks().get(who, 0) > now:
        return True
    hits = [t for t in _HITS.get(who, []) if now - t < 3600]
    minute = sum(1 for t in hits if now - t < 60)
    over = minute >= LOOKUP_PER_MINUTE or len(hits) >= LOOKUP_PER_HOUR
    hits.append(now)
    _HITS[who] = hits[-800:]
    if over:
        until = dict(_BLOCKS["until"])
        until[who] = now + BLOCK_SECONDS
        _BLOCKS["until"] = until
        write_blocks(until)
        return True
    return False


class handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")

    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        ip = client_ip(self.headers, self.client_address[0])
        if limited(ip):
            return self._json(429, {"ok": False, "error": "too many lookups from this address. Try again later."})

        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        want = urllib.parse.unquote(params.get("number", "")).strip().upper() if "number" in params else ""

        if want and not number_ok(want):
            # A number that cannot check out is answered exactly like a missing one.
            return self._json(404, {"ok": False, "found": False})

        try:
            registry = read_registry()
        except Exception:  # noqa: BLE001
            return self._json(502, {"ok": False, "error": "the registry is unavailable"})

        if not want:
            return self._json(200, {"ok": True, "count": len(registry.get("certificates", []))})
        hit = next((c for c in registry.get("certificates", [])
                    if str(c.get("number", "")).upper() == want), None)
        if not hit:
            return self._json(404, {"ok": False, "found": False})
        self._json(200, {
            "ok": True,
            "found": True,
            "number": hit.get("number"),
            "name": hit.get("name"),
            "course": hit.get("course"),
            "issued": hit.get("issued"),
            "score": hit.get("score"),
        })

    def do_POST(self):
        # Issuing lives at /api/exam/submit. Nothing can be minted here.
        self._json(405, {"ok": False, "error": "issuing moved to /api/exam/submit"})
