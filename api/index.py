"""Doctor Fix Pro build alerts and the course exam.

One Vercel Python function, standard library only, no dependencies.

  POST /api/index                Telegram webhook. Answers /start, /stop,
                                 /list and /lang immediately and writes the
                                 subscription to the private data repository.
                                 A start payload of l_<lang>__<codename> sets
                                 the chat's language from the page it was
                                 tapped on; a bare <codename> keeps the chat's
                                 stored language.
  GET  /api/index?job=check      Daily check, called by the Vercel cron after
                                 the site publishes. Reads the index the site
                                 already publishes, compares each subscribed
                                 codename with the last state, messages only
                                 what changed. Bearer CRON_SECRET only.
  POST /api/exam/start           {course} -> one-time exam token (rewritten to
                                 ?job=exam_start). The quiz page calls this when
                                 a student starts the exam.
  POST /api/exam/submit          {token, course, name, answers} -> the server
                                 scores the answers against its own key and, on
                                 a pass, issues a certificate number
                                 (?job=exam_submit).
  GET  /api/index?job=diag       Header and client-address report for the
                                 deployment, bearer CRON_SECRET only.

Nothing private lives in the public repository any more: subscriptions, build
state, exam tokens and the certificate registry are all in the private data
repository, read and written with STORE_TOKEN.

Environment:
  TELEGRAM_BOT_TOKEN        the notification bot's token
  TELEGRAM_WEBHOOK_SECRET   the secret_token given to setWebhook
  STORE_TOKEN               fine-grained token, contents read/write on STORE_REPO
  STORE_REPO                default elfaresgsm/doctorfix-notify-data (private)
  CRON_SECRET               random 32+ characters; the only cron credential
"""

import base64
import gzip
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import time
import zlib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
STORE_TOKEN = os.environ.get("STORE_TOKEN", "")
STORE_REPO = os.environ.get("STORE_REPO", "elfaresgsm/doctorfix-notify-data")
CRON_SECRET = os.environ.get("CRON_SECRET", "")
TG = os.environ.get("TG_API_BASE", "https://api.telegram.org").rstrip("/")
GH = os.environ.get("GITHUB_API_BASE", "https://api.github.com").rstrip("/")

SUBS = "subs.json"
STATE = "builds.json"
REGISTRY = "certificates.json"
EXAM_KEY = "exam_key.json"
EXAM_TOKENS = "exam_tokens.json"

ALLOWED_ORIGINS = (
    "https://doctorfixpro.vercel.app",
    "https://elfaresgsm.github.io",
    "http://localhost:8899",
    "http://127.0.0.1:8899",
)

TOKEN_TTL = 1800
START_PER_HOUR = 10
START_PER_DAY = 60
SUBMIT_PER_HOUR = 20
LOOKUP_PER_MINUTE = 60
LOOKUP_PER_HOUR = 600

SITE = "https://elfaresgsm.github.io/doctorfixpro"
DATA_URLS = [
    SITE + "/data/build-data.b64",
    "https://raw.githubusercontent.com/elfaresgsm/doctorfixpro/main/data/build-data.b64",
]
LANGS = ("ar", "en", "ru")
MAX_SUBS = 25

_INDEX_CACHE = {"data": None, "at": 0.0}


# ------------------------------------------------------------------ transport

def _request(url, data=None, headers=None, timeout=20, method=None):
    body = None
    hdrs = {"User-Agent": "doctorfix-notify/1.0"}
    if headers:
        hdrs.update(headers)
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read() or b"{}"
        try:
            return json.loads(raw)
        except ValueError:
            return {"ok": False, "description": "HTTP %s" % exc.code}


def tg(method, payload=None, timeout=15):
    if not BOT_TOKEN:
        return {"ok": False, "description": "no token"}
    return _request("%s/bot%s/%s" % (TG, BOT_TOKEN, method), payload or {}, timeout=timeout)


def store_headers():
    return {"Authorization": "Bearer " + STORE_TOKEN, "Accept": "application/vnd.github+json"}


def store_get(path):
    """(parsed json, sha) for a file in the private data repository."""
    if not STORE_TOKEN:
        raise RuntimeError("STORE_TOKEN is not set")
    res = _request("%s/repos/%s/contents/%s" % (GH, STORE_REPO, path), headers=store_headers())
    if not isinstance(res, dict):
        return None, None
    # Above 1 MB the contents API answers {"encoding": "none"} with no content.
    # Treating that as an empty file would let the next write wipe the file, so
    # it raises and the caller answers "store unavailable" instead. This check
    # has to come before the "no content means missing file" shortcut.
    if res.get("encoding") == "none" or (int(res.get("size") or 0) > 0 and not res.get("content")):
        raise RuntimeError("the store file is too large to read safely")
    if "content" not in res:
        return None, None
    raw = base64.b64decode(res["content"])
    try:
        return json.loads(raw), res.get("sha")
    except ValueError:
        return None, res.get("sha")


def store_put(path, doc, sha, message):
    """Write one file; raises urllib.error.HTTPError (409 = someone wrote first)."""
    if not STORE_TOKEN:
        raise RuntimeError("STORE_TOKEN is not set")
    payload = {
        "message": message,
        "content": base64.b64encode(json.dumps(doc, indent=1, sort_keys=True).encode()).decode(),
        "branch": "main",
    }
    if sha:
        payload["sha"] = sha
    body = json.dumps(payload).encode()
    req = urllib.request.Request("%s/repos/%s/contents/%s" % (GH, STORE_REPO, path),
                                 data=body, method="PUT",
                                 headers=dict(store_headers(), **{"Content-Type": "application/json"}))
    with urllib.request.urlopen(req, timeout=20) as res:
        return json.loads(res.read() or b"{}")


# --------------------------------------------------------------- addresses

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
    return hashlib.sha256(("dfp-notify:" + (ip or "")).encode()).hexdigest()[:16]


def cron_ok(headers):
    """Bearer CRON_SECRET in constant time. No header-only shortcut."""
    if len(CRON_SECRET) < 24:
        return False
    auth = headers.get("authorization") or ""
    if not auth.startswith("Bearer "):
        return False
    return hmac.compare_digest(auth[7:].strip().encode(), CRON_SECRET.encode())


# --------------------------------------------------------------------- index

def fetch_index():
    now = time.time()
    if _INDEX_CACHE["data"] is not None and now - _INDEX_CACHE["at"] < 600:
        return _INDEX_CACHE["data"]
    for url in DATA_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "doctorfix-notify/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
            payload = base64.b64decode(raw.strip())
            try:
                payload = gzip.decompress(payload)
            except OSError:
                pass
            data = json.loads(payload)
            if isinstance(data, dict) and "rows" in data:
                _INDEX_CACHE["data"] = data
                _INDEX_CACHE["at"] = now
                return data
        except Exception:  # noqa: BLE001 - try the next source
            continue
    return None


def by_code(data):
    out = {}
    for row in (data or {}).get("rows") or []:
        code = norm_code(row.get("c"))
        if code:
            out.setdefault(code, []).append(row)
    for rows in out.values():
        rows.sort(key=lambda r: (str(r.get("b") or ""), str(r.get("v") or "")), reverse=True)
    return out


def signature(rows):
    keys = sorted(str(r.get("u") or "%s|%s|%s" % (r.get("b"), r.get("v"), r.get("f"))) for r in rows)
    return hashlib.sha1("\n".join(keys).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- text helpers

def norm_code(value):
    return "".join(ch for ch in (value or "").strip().lower() if ch.isalnum() or ch in "_-.")


def escape(text):
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def human_size(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n >= 1024 ** 3:
        return "%.2f GB" % (n / 1024 ** 3)
    return "%.0f MB" % (n / 1024 ** 2)


L = {
    "ar": {
        "new_title": "\U0001F514 <b>بناء جديد</b>",
        "download": "تحميل", "page": "صفحة الجهاز", "recovery": "ريكفري",
        "welcome": ("أهلاً بك في <b>Doctor Fix Pro</b>.\n\nأرسل الاسم البرمجي لجهازك للاشتراك، مثل:\n"
                    "<code>/start a15</code>\n\nوستصلك رسالة عند صدور بناء جديد لجهازك.\nقائمة الأجهزة: "
                    + SITE + "/devices.html"),
        "bad_code": "لم أجد هذا الجهاز في الفهرس: <code>{code}</code>\nجرّب الاسم البرمجي كما يظهر في رابط صفحة الجهاز.",
        "subscribed": "✅ تم الاشتراك: <b>{device}</b> (<code>{code}</code>)\nسنرسل لك رسالة عند صدور بناء جديد.\n{latest}",
        "already": "أنت مشترك بالفعل في <code>{code}</code>.",
        "limit": "وصلت إلى الحد الأقصى ({n} أجهزة). أرسل /stop &lt;code&gt; لإلغاء أحدها.",
        "list_empty": "لا توجد اشتراكات بعد.\nأرسل <code>/start a15</code> للاشتراك.",
        "list": "اشتراكاتك:\n{items}",
        "stopped": "تم إلغاء الاشتراك في <code>{code}</code>.",
        "stopped_all": "تم إلغاء كل اشتراكاتك.",
        "not_subbed": "أنت غير مشترك في <code>{code}</code>.",
        "lang_set": "تم اختيار اللغة: العربية.",
        "lang_usage": "اللغات: /lang ar | en | ru",
        "unknown": "أوامر البوت:\n/start &lt;codename&gt; — اشتراك\n/stop &lt;codename&gt; — إلغاء\n/list — اشتراكاتك\n/lang ar|en|ru — اللغة",
        "latest": "آخر بناء في الفهرس: {date} — {rom} {version}",
    },
    "en": {
        "new_title": "\U0001F514 <b>New build</b>",
        "download": "Download", "page": "Device page", "recovery": "recovery",
        "welcome": ("Welcome to <b>Doctor Fix Pro</b>.\n\nSend your device codename to subscribe, for example:\n"
                    "<code>/start a15</code>\n\nYou get a message when a new build for your device appears.\nDevice list: "
                    + SITE + "/devices.html"),
        "bad_code": "That device is not in the index: <code>{code}</code>\nTry the codename as it appears in the device page URL.",
        "subscribed": "✅ Subscribed: <b>{device}</b> (<code>{code}</code>)\nWe will message you when a new build appears.\n{latest}",
        "already": "You are already subscribed to <code>{code}</code>.",
        "limit": "You have reached the limit ({n} devices). Send /stop &lt;code&gt; to free one.",
        "list_empty": "No subscriptions yet.\nSend <code>/start a15</code> to subscribe.",
        "list": "Your subscriptions:\n{items}",
        "stopped": "Unsubscribed from <code>{code}</code>.",
        "stopped_all": "All your subscriptions are removed.",
        "not_subbed": "You are not subscribed to <code>{code}</code>.",
        "lang_set": "Language set: English.",
        "lang_usage": "Languages: /lang ar | en | ru",
        "unknown": "Bot commands:\n/start &lt;codename&gt; — subscribe\n/stop &lt;codename&gt; — unsubscribe\n/list — your subscriptions\n/lang ar|en|ru — language",
        "latest": "Latest in the index: {date} — {rom} {version}",
    },
    "ru": {
        "new_title": "\U0001F514 <b>Новая сборка</b>",
        "download": "Скачать", "page": "Страница устройства", "recovery": "recovery",
        "welcome": ("Добро пожаловать в <b>Doctor Fix Pro</b>.\n\nОтправьте кодовое имя устройства, чтобы подписаться, например:\n"
                    "<code>/start a15</code>\n\nВы получите сообщение, когда появится новая сборка для вашего устройства.\nСписок устройств: "
                    + SITE + "/devices.html"),
        "bad_code": "Этого устройства нет в индексе: <code>{code}</code>\nПопробуйте кодовое имя из адреса страницы устройства.",
        "subscribed": "✅ Вы подписаны: <b>{device}</b> (<code>{code}</code>)\nМы напишем, когда появится новая сборка.\n{latest}",
        "already": "Вы уже подписаны на <code>{code}</code>.",
        "limit": "Достигнут предел ({n} устройств). Отправьте /stop &lt;code&gt;, чтобы освободить место.",
        "list_empty": "Подписок пока нет.\nОтправьте <code>/start a15</code>, чтобы подписаться.",
        "list": "Ваши подписки:\n{items}",
        "stopped": "Вы отписались от <code>{code}</code>.",
        "stopped_all": "Все ваши подписки удалены.",
        "not_subbed": "Вы не подписаны на <code>{code}</code>.",
        "lang_set": "Язык выбран: русский.",
        "lang_usage": "Языки: /lang ar | en | ru",
        "unknown": "Команды бота:\n/start &lt;codename&gt; — подписка\n/stop &lt;codename&gt; — отписка\n/list — ваши подписки\n/lang ar|en|ru — язык",
        "latest": "Последнее в индексе: {date} — {rom} {version}",
    },
}


def t(lang, key, **kw):
    table = L.get(lang) or L["ar"]
    text = table.get(key) or L["en"].get(key, key)
    try:
        return text.format(**kw)
    except (KeyError, IndexError):
        return text


def device_page(code):
    return "%s/device/%s.html" % (SITE, code)


def build_block(row, lang):
    labels = L[lang]
    device = escape(row.get("d") or row.get("c") or "")
    rom = escape(row.get("f") or row.get("r") or "")
    version = escape(row.get("v") or "")
    date = escape(row.get("b") or "")
    size = human_size(row.get("z"))
    lines = ["\U0001F4F1 <b>%s</b>" % device]
    if rom or version:
        lines.append("\U0001F9E9 %s" % (" ".join(x for x in (rom, version) if x)).strip())
    meta = " · ".join(x for x in (date, size) if x)
    if meta:
        lines.append("\U0001F4C5 %s" % meta)
    if row.get("u"):
        lines.append('⬇️ <a href="%s">%s</a>' % (escape(row["u"]), labels["download"]))
    if row.get("ri"):
        lines.append('🛠 <a href="%s">%s</a>' % (escape(row["ri"]), labels["recovery"]))
    return "\n".join(lines)


def new_build_message(code, rows):
    blocks = []
    for lang in LANGS:
        head = "%s · <code>%s</code>" % (L[lang]["new_title"], escape(code))
        body = "\n\n".join(build_block(row, lang) for row in rows[:3])
        page = 'ℹ️ <a href="%s">%s</a>' % (escape(device_page(code)), L[lang]["page"])
        blocks.append(head + "\n" + body + "\n" + page)
    text = "\n\n· · ·\n\n".join(blocks)
    footer = "لإلغاء الاشتراك أرسل /stop\nUnsubscribe: /stop · Отписка: /stop"
    return text + "\n\n" + footer


# ------------------------------------------------------------------ commands

def handle_update(update, subs, sha):
    """Handle one Telegram update. Returns (reply text or None, changed, new sha)."""
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return None, False, sha
    chat = msg.get("chat") or {}
    if (chat.get("type") or "private") != "private":
        return None, False, sha
    chat_id = chat.get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text.startswith("/"):
        return None, False, sha

    user = subs.setdefault(str(chat_id), {})
    user.setdefault("lang", "ar")
    user.setdefault("codes", [])
    lang = user.get("lang") or "ar"

    head, _, rest = text.partition(" ")
    head = head.split("@", 1)[0].lower()
    arg = rest.strip()
    changed = False
    reply = None

    if head == "/start":
        # A device page can carry the language of the page it was tapped on:
        # t.me/<bot>?start=l_<lang>__<codename>. Telegram allows letters,
        # digits, underscore and hyphen in a start payload, and codenames carry
        # underscores, so l_xx__ is the separator. A bare codename still works.
        payload = (arg or "").strip()
        prefixed = re.match(r"^l_([A-Za-z]{2})__(.+)$", payload)
        if prefixed:
            want = prefixed.group(1).lower()
            payload = prefixed.group(2)
            if want in LANGS:
                lang = want
            elif want != "ar":
                # A page language the bot does not speak: answer in English,
                # which is the wider second language, rather than Arabic.
                lang = "en"
            if user.get("lang") != lang:
                user["lang"] = lang
                changed = True
        code = norm_code(payload)
        if not code:
            reply = t(lang, "welcome")
        else:
            rows = by_code(fetch_index()).get(code) or []
            if not rows:
                reply = t(lang, "bad_code", code=escape(code))
            elif code in user["codes"]:
                reply = t(lang, "already", code=escape(code))
            elif len(user["codes"]) >= MAX_SUBS:
                reply = t(lang, "limit", n=MAX_SUBS)
            else:
                user["codes"] = sorted(set(user["codes"] + [code]))
                user["active"] = True
                changed = True
                newest = rows[0]
                reply = t(lang, "subscribed", device=escape(newest.get("d") or code),
                          code=escape(code),
                          latest=t(lang, "latest", date=escape(newest.get("b") or "—"),
                                   rom=escape(newest.get("f") or ""),
                                   version=escape(newest.get("v") or "")))
    elif head == "/stop":
        code = norm_code(arg)
        if code:
            if code in user["codes"]:
                user["codes"].remove(code)
                changed = True
                reply = t(lang, "stopped", code=escape(code))
            else:
                reply = t(lang, "not_subbed", code=escape(code))
        else:
            if user["codes"]:
                user["codes"] = []
                changed = True
            reply = t(lang, "stopped_all")
    elif head == "/list":
        if not user["codes"]:
            reply = t(lang, "list_empty")
        else:
            names = by_code(fetch_index())
            items = []
            for code in user["codes"]:
                rows = names.get(code)
                label = "%s (%s)" % (rows[0].get("d") or code, code) if rows else code
                items.append("• " + escape(label))
            reply = t(lang, "list", items="\n".join(items))
    elif head == "/lang":
        want = (arg or "").strip().lower()
        if want in LANGS:
            user["lang"] = want
            changed = True
            reply = t(want, "lang_set")
        else:
            reply = t(lang, "lang_usage")
    else:
        reply = t(lang, "unknown")

    return reply, changed, sha


# ---------------------------------------------------------------- daily check

def run_check():
    subs_doc, subs_sha = store_get(SUBS)
    subs = (subs_doc or {}).get("subs") or {}
    state, state_sha = store_get(STATE)
    state = state or {}
    codes_state = state.get("codes") or {}
    inactive = set(str(x) for x in (state.get("inactive") or []))

    wanted = set()
    for chat_id, user in subs.items():
        if isinstance(user, dict) and user.get("active") is not False and str(chat_id) not in inactive:
            wanted.update(user.get("codes") or [])
    if not wanted:
        state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        store_put(STATE, state, state_sha, "state: no subscribers")
        return {"checked": 0, "sent": 0, "note": "no subscribers"}

    data = fetch_index()
    if not data:
        return {"error": "index unavailable"}
    codes = by_code(data)
    sent = 0
    failures = 0

    for code in sorted(wanted):
        rows = codes.get(code) or []
        if not rows:
            continue
        sig = signature(rows)
        prev = codes_state.get(code)
        codes_state[code] = {"sig": sig, "seen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                             "u": [r.get("u") for r in rows][:20]}
        if not prev or prev.get("sig") == sig:
            continue
        seen_urls = set(prev.get("u") or [])
        new_rows = [r for r in rows if r.get("u") not in seen_urls] or [rows[0]]
        for chat_id, user in subs.items():
            if not isinstance(user, dict) or code not in (user.get("codes") or []):
                continue
            if str(chat_id) in inactive or user.get("active") is False:
                continue
            res = tg("sendMessage", {
                "chat_id": chat_id,
                "text": new_build_message(code, new_rows),
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            })
            if res.get("ok"):
                sent += 1
            else:
                failures += 1
                desc = (res.get("description") or "").lower()
                if "blocked" in desc or "chat not found" in desc:
                    inactive.add(str(chat_id))

    state["codes"] = codes_state
    state["inactive"] = sorted(inactive)
    state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state["index_generated"] = data.get("generated")
    store_put(STATE, state, state_sha, "state: %d sent" % sent)
    return {"checked": len(wanted), "sent": sent, "failures": failures}


# ----------------------------------------------------------------------- exam

B36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def clean_name(value):
    """A name as it may appear on a certificate: printable, bounded, no markup."""
    text = str(value or "")
    text = re.sub(r"<[^>]*>", "", text)
    text = "".join(ch for ch in text if ch.isprintable())
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) < 2 or len(text) > 60:
        return ""
    if not re.search(r"[^\W\d_]", text, re.UNICODE):
        return ""
    return text


def check_char(payload):
    return B36[zlib.crc32(payload.encode()) % 36]


def new_number(taken):
    year = datetime.now(timezone.utc).year
    for _ in range(30):
        body = "%08X" % random.randrange(16 ** 8)
        num = "DFP-%d-%s-%s" % (year, body, check_char("%d%s" % (year, body)))
        if num not in taken:
            return num
    raise RuntimeError("could not allocate a number")


def number_ok(value):
    """Structure plus check character, so the number space cannot be scanned."""
    parts = str(value or "").upper().split("-")
    if len(parts) != 4 or parts[0] != "DFP":
        return False
    year, body, chk = parts[1], parts[2], parts[3]
    if len(year) != 4 or not year.isdigit():
        return False
    if len(body) != 8 or any(c not in "0123456789ABCDEF" for c in body):
        return False
    return chk == check_char(year + body)


def load_courses():
    """The answer key lives only in the private repository, never in a client."""
    doc, _ = store_get(EXAM_KEY)
    out = {}
    for name, spec in ((doc or {}).get("courses") or {}).items():
        try:
            key = [int(x) for x in (spec.get("key") or [])]
            total = int(spec.get("total") or len(key))
            mark = int(spec.get("pass") or 0)
        except (TypeError, ValueError):
            continue
        if not key or total != len(key) or mark < 1 or mark > total:
            continue
        if any(a < 0 or a > 2 for a in key):
            continue
        out[name] = {"title": spec.get("title") or name, "pass": mark, "total": total, "key": key}
    return out


def exam_start(body, ip):
    course = str(body.get("course") or "").strip()
    courses = load_courses()
    spec = courses.get(course)
    if not spec:
        return 400, {"ok": False, "error": "unknown course"}
    now = time.time()
    doc, sha = store_get(EXAM_TOKENS)
    entries = {k: v for k, v in ((doc or {}).get("tokens") or {}).items()
               if isinstance(v, dict) and now - float(v.get("at") or 0) < 86400}
    who = ip_hash(ip)
    hour = sum(1 for v in entries.values() if v.get("ip") == who and now - float(v.get("at") or 0) < 3600)
    day = sum(1 for v in entries.values() if v.get("ip") == who)
    if hour >= START_PER_HOUR or day >= START_PER_DAY:
        return 429, {"ok": False, "error": "too many exam starts from this address. Try again later."}
    token = secrets.token_urlsafe(24)
    entries[hashlib.sha256(token.encode()).hexdigest()] = {
        "course": course, "at": now, "exp": now + TOKEN_TTL, "used": False, "ip": who,
    }
    store_put(EXAM_TOKENS, {"version": 1, "tokens": entries}, sha, "exam token issued")
    return 200, {"ok": True, "token": token, "course": course,
                 "questions": spec["total"], "pass": spec["pass"], "expires_in": TOKEN_TTL}


def exam_submit(body, ip):
    token = str(body.get("token") or "")
    course = str(body.get("course") or "").strip()
    name = clean_name(body.get("name"))
    answers = body.get("answers")
    if len(token) < 20 or len(token) > 200:
        return 400, {"ok": False, "error": "a token from /api/exam/start is required"}
    courses = load_courses()
    spec = courses.get(course)
    if not spec:
        return 400, {"ok": False, "error": "unknown course"}
    if not name:
        return 400, {"ok": False, "error": "a name of 2 to 60 letters is required"}
    if not isinstance(answers, list) or len(answers) != spec["total"]:
        return 400, {"ok": False, "error": "expected %d answers" % spec["total"]}
    try:
        answers = [int(a) for a in answers]
    except (TypeError, ValueError):
        return 400, {"ok": False, "error": "answers must be numbers"}
    if any(a < 0 or a > 2 for a in answers):
        return 400, {"ok": False, "error": "answers must be 0, 1 or 2"}

    now = time.time()
    doc, sha = store_get(EXAM_TOKENS)
    entries = (doc or {}).get("tokens") or {}
    key = hashlib.sha256(token.encode()).hexdigest()
    rec = entries.get(key)
    if not isinstance(rec, dict):
        return 400, {"ok": False, "error": "unknown token"}
    if rec.get("used"):
        return 400, {"ok": False, "error": "this token has already been used"}
    if float(rec.get("exp") or 0) < now:
        return 400, {"ok": False, "error": "this token has expired"}
    if rec.get("course") != course:
        return 400, {"ok": False, "error": "this token belongs to another course"}
    who = ip_hash(ip)
    recent = sum(1 for v in entries.values()
                 if isinstance(v, dict) and v.get("used") and v.get("ip") == who
                 and now - float(v.get("used_at") or 0) < 3600)
    if recent >= SUBMIT_PER_HOUR:
        return 429, {"ok": False, "error": "too many submissions from this address. Try again later."}

    score = sum(1 for given, right in zip(answers, spec["key"]) if given == right)
    passed = score >= spec["pass"]

    # Mark the token used first: a token can never score twice.
    rec["used"] = True
    rec["used_at"] = now
    rec["score"] = score
    store_put(EXAM_TOKENS, {"version": 1, "tokens": entries}, sha, "exam token used")

    if not passed:
        return 200, {"ok": True, "passed": False, "score": score, "total": spec["total"]}

    registry, rsha = store_get(REGISTRY)
    registry = registry or {"certificates": []}
    taken = {str(c.get("number", "")).upper() for c in registry.get("certificates", [])}
    number = new_number(taken)
    issued = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    record = {
        "number": number, "name": name, "course": course,
        "score": "%d/%d" % (score, spec["total"]), "issued": issued,
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    registry.setdefault("certificates", []).append(record)
    if len(json.dumps(registry, sort_keys=True).encode()) > 900000:
        return 503, {"ok": False, "error": "the certificate registry is full; tell the site owner"}
    try:
        store_put(REGISTRY, registry, rsha, "certificate %s" % number)
    except urllib.error.HTTPError as err:
        if err.code != 409:
            raise
        registry, rsha = store_get(REGISTRY)
        registry = registry or {"certificates": []}
        registry.setdefault("certificates", []).append(record)
        store_put(REGISTRY, registry, rsha, "certificate %s" % number)
    return 200, {"ok": True, "passed": True, "score": score, "total": spec["total"],
                 "number": number, "issued": issued}


# -------------------------------------------------------------------- handler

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

    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        job = (query.get("job") or [""])[0]
        if job in ("check", "diag"):
            if not cron_ok(self.headers):
                return self._send(401, {"error": "unauthorized"})
            if job == "diag":
                keep = ("x-real-ip", "x-vercel-forwarded-for", "x-forwarded-for",
                        "x-vercel-id", "user-agent")
                return self._send(200, {
                    "ip": client_ip(self.headers, self.client_address[0]),
                    "headers": {k: self.headers.get(k) for k in keep},
                    "store_repo": STORE_REPO,
                    "cron_secret_set": len(CRON_SECRET) >= 24,
                })
            try:
                return self._send(200, run_check())
            except Exception as exc:  # noqa: BLE001
                return self._send(500, {"error": str(exc)})
        return self._send(200, {"ok": True, "service": "doctorfix-notify"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        job = (urllib.parse.parse_qs(parsed.query).get("job") or [""])[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"

        if job in ("exam_start", "exam_submit"):
            if length > 4000:
                return self._send(413, {"ok": False, "error": "body too large"})
            try:
                body = json.loads(raw or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._send(400, {"ok": False, "error": "bad json"})
            ip = client_ip(self.headers, self.client_address[0])
            try:
                if job == "exam_start":
                    status, payload = exam_start(body, ip)
                else:
                    status, payload = exam_submit(body, ip)
            except Exception:  # noqa: BLE001 - never leak internals
                return self._send(502, {"ok": False, "error": "the exam store is unavailable"})
            return self._send(status, payload)

        if WEBHOOK_SECRET and self.headers.get("x-telegram-bot-api-secret-token") != WEBHOOK_SECRET:
            return self._send(401, {"error": "bad secret"})
        try:
            update = json.loads(raw or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})

        # Answer the user first: the reply is what they are waiting for, and the
        # subscription write is the slow part.
        try:
            subs_doc, sha = store_get(SUBS)
            subs = (subs_doc or {}).get("subs") or {}
            reply, changed, _ = handle_update(update, subs, sha)
            if reply:
                msg = update.get("message") or {}
                tg("sendMessage", {
                    "chat_id": (msg.get("chat") or {}).get("id"),
                    "text": reply,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                })
            if changed:
                doc = {"version": 1, "subs": subs}
                try:
                    store_put(SUBS, doc, sha, "subscription change via webhook")
                except urllib.error.HTTPError as err:
                    if err.code != 409:
                        raise
                    # someone else wrote between our read and our write: retry once
                    _, fresh_sha = store_get(SUBS)
                    store_put(SUBS, doc, fresh_sha, "subscription change via webhook (retry)")
        except Exception as exc:  # noqa: BLE001
            return self._send(500, {"error": str(exc)})
        return self._send(200, {"ok": True})
