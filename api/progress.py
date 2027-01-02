"""Doctor Fix Pro course progress: a student's ticks, synced without an account.

One Vercel Python function, standard library only, no dependencies.

  GET  /api/progress?code=DFP-XXXXX      one student's record: {"mask": 1234}
  POST /api/progress {new: true}         a fresh code, made by the server
  POST /api/progress {code, mask}        store that student's ticks

The shape is the one the site already speaks
  The learning section keeps a student's finished lessons as one 20-bit mask:
  bit n-1 of the first course, then bit 10+n-1 of the second. The course pages
  already build that mask and carry it in a code, DFP-XXXXX: base32 characters
  plus a check character, so a typo is refused instead of quietly showing
  someone else's ticks. This endpoint stores exactly that mask, which is why
  switching the site from "the code carries the ticks" to "the code names a
  record on the server" is a change of where load() and save() read and write.

  Codes issued here carry six base32 characters (30 bits) and a check
  character, DFP-XXXXXXX. Four-character codes are still accepted on read and
  write so nothing already printed stops working, but they are never issued:
  four characters plus a check is only 32,768 possible codes, which one address
  could walk in a few hours. Six makes that 33 million and hopeless.

What it stores, and what it does not
  progress.json in the private data repository: one entry per code, holding the
  mask and the last time it changed. No name, no email, no address, no device,
  no IP. Whoever holds the code holds that record and nothing else, and a lost
  code costs one course's ticks. Nothing here can issue a certificate and
  nothing here is shown to anyone but the holder.

Environment:
  STORE_TOKEN   fine-grained token, contents read/write on STORE_REPO
  STORE_REPO    default elfaresgsm/doctorfix-notify-data (private)
"""

import base64
import hashlib
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler

STORE_TOKEN = os.environ.get("STORE_TOKEN", "")
STORE_REPO = os.environ.get("STORE_REPO", "elfaresgsm/doctorfix-notify-data")
GH = os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/")
PROGRESS = "progress.json"

ALLOWED_ORIGINS = (
    "https://doctorfixpro.vercel.app",
    "https://elfaresgsm.github.io",
    "http://localhost:8899",
    "http://127.0.0.1:8899",
)

# The site's alphabet: no 0, O, 1 or I, because a code gets read aloud.
B32 = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_RE = re.compile(r"^DFP-([%s]{4}|[%s]{6})([%s])$" % (B32, B32, B32))
CODE_LENGTH = 6  # 30 bits: enumeration is not a practical attack
MASK_BITS = 20  # ten lessons per course, two courses; the site's bit layout
MAX_STUDENTS = 15000  # about 800 KB of a 1 MB file: the cap fires before the cliff
MAX_BYTES = 900000  # the contents API stops returning content above 1 MB
READ_PER_MINUTE = 60
WRITE_PER_MINUTE = 30
WRITE_PER_HOUR = 300
CACHE_SECONDS = 10  # one GitHub read serves every lookup in this window

_HITS = {}
_CACHE = {"doc": None, "sha": None, "at": 0.0}


def check_char(body):
    return B32[zlib.crc32(body.encode()) % 32]


def code_ok(value):
    m = CODE_RE.match(str(value or "").strip().upper())
    if not m:
        return False
    return check_char(m.group(1)) == m.group(2)


def make_code():
    body = "".join(secrets.choice(B32) for _ in range(CODE_LENGTH))
    return "DFP-%s%s" % (body, check_char(body))


def client_ip(headers, fallback=""):
    """The address the platform saw, never the caller's own header."""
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
    return hashlib.sha256(("dfp-progress:" + (ip or "")).encode()).hexdigest()[:16]


def limited(ip, write):
    now = time.time()
    who = ip_hash(ip)
    hits = [t for t in _HITS.get(who, []) if now - t < 3600]
    minute = sum(1 for t in hits if now - t < 60)
    over = minute >= (WRITE_PER_MINUTE if write else READ_PER_MINUTE)
    if write and len(hits) >= WRITE_PER_HOUR:
        over = True
    hits.append(now)
    _HITS[who] = hits[-1200:]
    return over


def store_headers():
    return {"Authorization": "Bearer " + STORE_TOKEN, "Accept": "application/vnd.github+json",
            "User-Agent": "doctorfix-progress/1.0"}


def store_get(cached=True):
    """The document and its sha. Reads are cached for a moment: this token is
    shared with the certificate and exam endpoints, which need it more."""
    now = time.time()
    if cached and _CACHE["doc"] is not None and now - _CACHE["at"] < CACHE_SECONDS:
        return _CACHE["doc"], _CACHE["sha"]
    if not STORE_TOKEN:
        raise RuntimeError("STORE_TOKEN is not set")
    url = "%s/repos/%s/contents/%s" % (GH, STORE_REPO, PROGRESS)
    req = urllib.request.Request(url, headers=store_headers())
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            payload = json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            doc = {"students": {}}
            _CACHE.update(doc=doc, sha=None, at=now)
            return doc, None
        raise
    # Above 1 MB the contents API stops returning content and answers
    # {"encoding": "none"} instead. Treating that as an empty store would let the
    # next write replace every student with one, so it is refused outright.
    size = int(payload.get("size") or 0)
    if payload.get("encoding") == "none" or not payload.get("content"):
        if size > 0:
            raise RuntimeError("the progress file is too large to read safely")
        doc = {"students": {}}
    else:
        raw = base64.b64decode(payload.get("content", "")).decode() or "{}"
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = {"students": {}}
    doc.setdefault("students", {})
    _CACHE.update(doc=doc, sha=payload.get("sha"), at=now)
    return doc, payload.get("sha")


def store_put(doc, sha, message):
    url = "%s/repos/%s/contents/%s" % (GH, STORE_REPO, PROGRESS)
    body = {"message": message, "branch": "main",
            "content": base64.b64encode(json.dumps(doc, sort_keys=True).encode()).decode()}
    if sha:
        body["sha"] = sha
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="PUT",
                                 headers=dict(store_headers(), **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=20) as res:
        payload = json.loads(res.read() or b"{}")
    _CACHE.update(doc=doc, sha=(payload.get("content") or {}).get("sha"), at=time.time())


class handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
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
        if limited(ip, False):
            return self._json(429, {"ok": False, "error": "too many lookups from this address. Try again later."})
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        code = urllib.parse.unquote(params.get("code", "")).strip().upper() if "code" in params else ""
        if not code:
            return self._json(400, {"ok": False, "error": "a code is required"})
        if not code_ok(code):
            return self._json(400, {"ok": False, "error": "that is not a code we issue"})
        try:
            doc, _ = store_get()
        except Exception:  # noqa: BLE001
            return self._json(502, {"ok": False, "error": "the progress store is unavailable"})
        rec = doc["students"].get(code) or {}
        return self._json(200, {"ok": True, "code": code, "mask": int(rec.get("mask") or 0)})

    def do_POST(self):
        ip = client_ip(self.headers, self.client_address[0])
        if limited(ip, True):
            return self._json(429, {"ok": False, "error": "too many changes from this address. Try again later."})
        try:
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(min(length, 4096)) or b"{}")
        except ValueError:
            return self._json(400, {"ok": False, "error": "bad json"})
        if body.get("new") is True:
            return self._json(200, {"ok": True, "code": make_code()})
        code = str(body.get("code") or "").strip().upper()
        if not code_ok(code):
            return self._json(400, {"ok": False, "error": "that is not a code we issue"})
        try:
            mask = int(body.get("mask"))
        except (TypeError, ValueError):
            return self._json(400, {"ok": False, "error": "a mask is required"})
        if mask < 0 or mask >= (1 << MASK_BITS):
            return self._json(400, {"ok": False, "error": "that mask does not fit the courses"})

        # Read, change, write, and on a lost race read again and retry: two
        # students ticking a lesson in the same second must both keep theirs.
        # A write always reads fresh: a cached sha would lose that race for sure.
        for attempt in range(3):
            try:
                doc, sha = store_get(cached=False)
            except Exception:  # noqa: BLE001
                return self._json(502, {"ok": False, "error": "the progress store is unavailable"})
            students = doc["students"]
            if code not in students and len(students) >= MAX_STUDENTS:
                return self._json(503, {"ok": False, "error": "the progress store is full"})
            students[code] = {"mask": mask, "at": int(time.time())}
            if len(json.dumps(doc, sort_keys=True).encode()) > MAX_BYTES:
                return self._json(503, {"ok": False,
                                        "error": "the progress store is full; your ticks are kept in this browser"})
            try:
                store_put(doc, sha, "progress: %s" % code)
                return self._json(200, {"ok": True, "code": code, "mask": mask})
            except urllib.error.HTTPError as err:
                if err.code not in (409, 422) or attempt == 2:
                    return self._json(502, {"ok": False, "error": "the progress store refused the write"})
            except Exception:  # noqa: BLE001
                if attempt == 2:
                    return self._json(502, {"ok": False, "error": "the progress store is unavailable"})
            time.sleep(0.4)
        return self._json(502, {"ok": False, "error": "the progress store is busy"})
