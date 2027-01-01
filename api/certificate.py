"""Doctor Fix Pro course certificates: issue a number, store the record.

One Vercel Python function, standard library only, no dependencies.

  POST /api/certificate   body {"name": str, "course": str, "score": int,
                                "total": int}
                          Validates, issues a number, appends one record to
                          certificates.json in this repository and returns it.
                          No record written, no number returned.
  GET  /api/certificate?number=DFP-...   one lookup, for the verification page.
  GET  /api/certificate                  the whole registry (counts only).

The registry in this repository is the only authority: a number exists because
this function wrote it. The verification page reads the registry, never the
certificate.

Environment:
  GITHUB_TOKEN   fine-grained token, contents read/write on SUBS_REPO
  SUBS_REPO      default elfaresgsm/doctorfix-notify
"""

import json
import os
import random
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

GH_TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("SUBS_REPO", "elfaresgsm/doctorfix-notify")
GH = os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/")
REGISTRY = "certificates.json"

COURSES = {"phone-repair-from-zero": {"title": "Phone repair from zero", "pass": 16, "total": 20}}
ALLOWED_ORIGINS = (
    "https://doctorfixpro.vercel.app",
    "https://elfaresgsm.github.io",
    "http://localhost:8899",
    "http://127.0.0.1:8899",
)
DAILY_CAP = int(os.environ.get("CERT_DAILY_CAP", "40"))
IP_WINDOW_SECONDS = 3600
IP_MAX_PER_WINDOW = 3

_IP_HITS = {}
_LAST_WRITE = {"at": 0.0}


def _request(url, data=None, headers=None, timeout=20, method=None):
    body = None
    hdrs = {"User-Agent": "doctorfix-certificate/1.0"}
    if headers:
        hdrs.update(headers)
    if data is not None:
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return res.status, json.loads(res.read().decode() or "{}")


def _gh_headers():
    return {
        "Authorization": "Bearer " + GH_TOKEN,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def read_registry():
    """The registry and the file sha the next write needs."""
    url = "%s/repos/%s/contents/%s" % (GH, REPO, REGISTRY)
    try:
        _, payload = _request(url, headers=_gh_headers())
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return {"certificates": []}, None
        raise
    import base64

    raw = base64.b64decode(payload.get("content", "")).decode() or "{}"
    return json.loads(raw), payload.get("sha")


def write_registry(registry, sha, message):
    import base64

    url = "%s/repos/%s/contents/%s" % (GH, REPO, REGISTRY)
    body = {
        "message": message,
        "content": base64.b64encode(json.dumps(registry, ensure_ascii=False, indent=2).encode()).decode(),
        "branch": "main",
    }
    if sha:
        body["sha"] = sha
    _, payload = _request(url, data=body, headers=_gh_headers(), method="PUT")
    return payload


def clean_name(value):
    """A name as it may appear on a certificate: printable, bounded, no markup."""
    text = str(value or "")
    text = re.sub(r"<[^>]*>", "", text)
    text = "".join(ch for ch in text if ch.isprintable())
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 2 or len(text) > 60:
        return ""
    if not re.search(r"[^\W\d_]", text, re.UNICODE):
        return ""  # letters only: a name is not a number
    return text


def new_number(taken):
    for _ in range(20):
        num = "DFP-%d-%s" % (datetime.now(timezone.utc).year, "%06X" % random.randrange(16 ** 6))
        if num not in taken:
            return num
    raise RuntimeError("could not allocate a number")


def rate_limited(ip, registry):
    now = time.time()
    hits = [t for t in _IP_HITS.get(ip, []) if now - t < IP_WINDOW_SECONDS]
    if len(hits) >= IP_MAX_PER_WINDOW:
        _IP_HITS[ip] = hits
        return "Too many certificates from this address. Try again later."
    hits.append(now)
    _IP_HITS[ip] = hits
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    made_today = sum(1 for c in registry.get("certificates", []) if str(c.get("issued", "")).startswith(today))
    if made_today >= DAILY_CAP:
        return "The daily limit for new certificates has been reached. Try again tomorrow."
    return ""


class handler(BaseHTTPRequestHandler):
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
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
        want = urllib.parse.unquote(params.get("number", "")).strip().upper() if "number" in params else ""
        try:
            registry, _ = read_registry()
        except Exception as err:  # noqa: BLE001
            self._json(502, {"ok": False, "error": "registry unreadable", "detail": str(err)[:120]})
            return
        if not want:
            self._json(200, {"ok": True, "count": len(registry.get("certificates", []))})
            return
        hit = next((c for c in registry.get("certificates", []) if str(c.get("number", "")).upper() == want), None)
        if not hit:
            self._json(404, {"ok": False, "found": False})
            return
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
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 2000:
            self._json(400, {"ok": False, "error": "bad request body"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode() or "{}")
        except ValueError:
            self._json(400, {"ok": False, "error": "bad json"})
            return

        name = clean_name(body.get("name"))
        course = str(body.get("course") or "")
        try:
            score = int(body.get("score"))
            total = int(body.get("total"))
        except (TypeError, ValueError):
            self._json(400, {"ok": False, "error": "score and total must be numbers"})
            return

        if not name:
            self._json(400, {"ok": False, "error": "a name of 2 to 60 letters is required"})
            return
        spec = COURSES.get(course)
        if not spec:
            self._json(400, {"ok": False, "error": "unknown course"})
            return
        if total != spec["total"] or score < spec["pass"] or score > spec["total"]:
            self._json(400, {"ok": False, "error": "not a passing result for this course"})
            return

        ip = (self.headers.get("X-Forwarded-For") or self.client_address[0] or "").split(",")[0].strip()
        try:
            registry, sha = read_registry()
        except Exception as err:  # noqa: BLE001
            self._json(502, {"ok": False, "error": "registry unreadable", "detail": str(err)[:120]})
            return
        blocked = rate_limited(ip, registry)
        if blocked:
            self._json(429, {"ok": False, "error": blocked})
            return

        taken = {str(c.get("number", "")).upper() for c in registry.get("certificates", [])}
        number = new_number(taken)
        issued = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        record = {
            "number": number,
            "name": name,
            "course": course,
            "score": "%d/%d" % (score, total),
            "issued": issued,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        registry.setdefault("certificates", []).append(record)
        try:
            write_registry(registry, sha, "certificate %s" % number)
        except urllib.error.HTTPError as err:
            if err.code == 409:  # someone else wrote first: re-read and retry once
                try:
                    registry, sha = read_registry()
                    registry.setdefault("certificates", []).append(record)
                    write_registry(registry, sha, "certificate %s" % number)
                except Exception as inner:  # noqa: BLE001
                    self._json(502, {"ok": False, "error": "could not store the certificate", "detail": str(inner)[:120]})
                    return
            else:
                self._json(502, {"ok": False, "error": "could not store the certificate", "detail": str(err)[:120]})
                return
        _LAST_WRITE["at"] = time.time()
        self._json(200, {"ok": True, "number": number, "issued": issued, "course": course})


import urllib.parse  # noqa: E402  (used in do_GET)
