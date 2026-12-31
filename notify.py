#!/usr/bin/env python3
"""Doctor Fix Pro build notifications.

One file, standard library only. Modes:

  poll   --seconds N   long-poll Telegram for commands, update subs.json
  check                read the build index, notify subscribers of new builds
  render CODE          print the message a subscriber would get (no network)
  whoami               print the bot username (needs the token)

Storage is two JSON files in this repository:
  subs.json   who is subscribed to which codename, and in which language
  state.json  the build signature last seen per codename (the diff base)

The bot is separate from the repair bot on Vercel: a different token, a
different process, no shared code path.
"""

import base64
import gzip
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SUBS_PATH = os.path.join(HERE, "subs.json")
STATE_PATH = os.path.join(HERE, "state.json")
BUILDS_PATH = os.path.join(HERE, "builds.json")

SITE = "https://elfaresgsm.github.io/doctorfixpro"
DATA_URLS = [
    SITE + "/data/build-data.b64",
    "https://raw.githubusercontent.com/elfaresgsm/doctorfixpro/main/data/build-data.b64",
]
CHANNEL = "https://t.me/russiagsm"

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
API_BASE = os.environ.get("TG_API_BASE", "https://api.telegram.org")
MAX_SUBS_PER_USER = 25
LANGS = ("ar", "en", "ru")


# ---------------------------------------------------------------- small utils

def load(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, ValueError):
        return default


def save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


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


def norm_code(value):
    return "".join(ch for ch in (value or "").strip().lower() if ch.isalnum() or ch in "_-.")


def escape(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# ------------------------------------------------------------- build index

def fetch_index():
    """Return the build index dict: {rows: [...], sections: [...], generated: ...}."""
    local = os.environ.get("INDEX_FILE")
    if local:
        with open(local, "r", encoding="utf-8") as fh:
            return json.load(fh)
    last_err = None
    for url in DATA_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "doctorfix-notify/1.0"})
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read()
            payload = base64.b64decode(raw.strip())
            try:
                payload = gzip.decompress(payload)
            except OSError:
                pass
            data = json.loads(payload)
            if not isinstance(data, dict) or "rows" not in data:
                raise ValueError("index has no rows")
            return data
        except Exception as exc:  # noqa: BLE001 - try the next source
            last_err = exc
            continue
    raise RuntimeError("build index unavailable: %s" % last_err)


def index_by_code(data):
    """{codename: [row, ...]} sorted newest build first."""
    out = {}
    for row in data.get("rows") or []:
        code = norm_code(row.get("c"))
        if code:
            out.setdefault(code, []).append(row)
    for rows in out.values():
        rows.sort(key=lambda r: (str(r.get("b") or ""), str(r.get("v") or "")), reverse=True)
    return out


def signature(rows):
    keys = sorted(str(r.get("u") or "%s|%s|%s" % (r.get("b"), r.get("v"), r.get("f"))) for r in rows)
    return hashlib.sha1("\n".join(keys).encode("utf-8")).hexdigest()


# ------------------------------------------------------------- Telegram API

def api(method, payload=None, timeout=60):
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    url = "%s/bot%s/%s" % (API_BASE.rstrip("/"), TOKEN, method)
    body = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read())
        except Exception:  # noqa: BLE001
            raise RuntimeError("telegram %s failed: HTTP %s" % (method, exc.code))


def send(chat_id, html, disable_preview=True):
    res = api("sendMessage", {
        "chat_id": chat_id,
        "text": html,
        "parse_mode": "HTML",
        "disable_web_page_preview": disable_preview,
    })
    if not res.get("ok"):
        err = res.get("description") or "unknown error"
        return False, err
    return True, ""


# ------------------------------------------------------------- message copy

L = {
    "ar": {
        "new_title": "🔔 <b>بناء جديد</b>",
        "download": "تحميل",
        "page": "صفحة الجهاز",
        "unsub": "لإلغاء الاشتراك أرسل /stop",
        "welcome": (
            "أهلاً بك في <b>Doctor Fix Pro</b>.\n\n"
            "أرسل الاسم البرمجي لجهازك للاشتراك، مثل:\n"
            "<code>/start a15</code>\n\n"
            "وستصلك رسالة عند صدور بناء جديد لجهازك.\n"
            "قائمة الأجهزة: " + SITE + "/devices.html"
        ),
        "bad_code": "لم أجد هذا الجهاز في الفهرس: <code>{code}</code>\nجرّب الاسم البرمجي كما يظهر في رابط صفحة الجهاز.",
        "subscribed": "✅ تم الاشتراك: <b>{device}</b> (<code>{code}</code>)\nسنرسل لك رسالة عند صدور بناء جديد.\n{latest}",
        "already": "أنت مشترك بالفعل في <code>{code}</code>.",
        "limit": "وصلت إلى الحد الأقصى ({n} أجهزة). أرسل /stop <code> للغاء أحدها.",
        "list_empty": "لا توجد اشتراكات بعد.\nأرسل <code>/start a15</code> للاشتراك.",
        "list": "اشتراكاتك:\n{items}",
        "stopped": "تم إلغاء الاشتراك في <code>{code}</code>.",
        "stopped_all": "تم إلغاء كل اشتراكاتك.",
        "not_subbed": "أنت غير مشترك في <code>{code}</code>.",
        "lang_set": "تم اختيار اللغة: العربية.",
        "lang_usage": "اللغات: /lang ar | en | ru",
        "unknown": "أوامر البوت:\n/start &lt;codename&gt; — اشتراك\n/stop &lt;codename&gt; — إلغاء\n/list — اشتراكاتك\n/lang ar|en|ru — اللغة",
        "latest": "آخر بناء في الفهرس: {date} — {rom} {version}",
        "no_builds": "لا يوجد بناء لهذا الجهاز في الفهرس اليوم.",
        "recovery": "ريكفري",
    },
    "en": {
        "new_title": "🔔 <b>New build</b>",
        "download": "Download",
        "page": "Device page",
        "unsub": "To unsubscribe send /stop",
        "welcome": (
            "Welcome to <b>Doctor Fix Pro</b>.\n\n"
            "Send your device codename to subscribe, for example:\n"
            "<code>/start a15</code>\n\n"
            "You get a message when a new build for your device appears.\n"
            "Device list: " + SITE + "/devices.html"
        ),
        "bad_code": "That device is not in the index: <code>{code}</code>\nTry the codename as it appears in the device page URL.",
        "subscribed": "✅ Subscribed: <b>{device}</b> (<code>{code}</code>)\nWe will message you when a new build appears.\n{latest}",
        "already": "You are already subscribed to <code>{code}</code>.",
        "limit": "You have reached the limit ({n} devices). Send /stop <code> to free one.",
        "list_empty": "No subscriptions yet.\nSend <code>/start a15</code> to subscribe.",
        "list": "Your subscriptions:\n{items}",
        "stopped": "Unsubscribed from <code>{code}</code>.",
        "stopped_all": "All your subscriptions are removed.",
        "not_subbed": "You are not subscribed to <code>{code}</code>.",
        "lang_set": "Language set: English.",
        "lang_usage": "Languages: /lang ar | en | ru",
        "unknown": "Bot commands:\n/start &lt;codename&gt; — subscribe\n/stop &lt;codename&gt; — unsubscribe\n/list — your subscriptions\n/lang ar|en|ru — language",
        "latest": "Latest in the index: {date} — {rom} {version}",
        "no_builds": "No build for this device in today's index.",
        "recovery": "recovery",
    },
    "ru": {
        "new_title": "🔔 <b>Новая сборка</b>",
        "download": "Скачать",
        "page": "Страница устройства",
        "unsub": "Чтобы отписаться, отправьте /stop",
        "welcome": (
            "Добро пожаловать в <b>Doctor Fix Pro</b>.\n\n"
            "Отправьте кодовое имя устройства, чтобы подписаться, например:\n"
            "<code>/start a15</code>\n\n"
            "Вы получите сообщение, когда появится новая сборка для вашего устройства.\n"
            "Список устройств: " + SITE + "/devices.html"
        ),
        "bad_code": "Этого устройства нет в индексе: <code>{code}</code>\nПопробуйте кодовое имя из адреса страницы устройства.",
        "subscribed": "✅ Вы подписаны: <b>{device}</b> (<code>{code}</code>)\nМы напишем, когда появится новая сборка.\n{latest}",
        "already": "Вы уже подписаны на <code>{code}</code>.",
        "limit": "Достигнут предел ({n} устройств). Отправьте /stop <code>, чтобы освободить место.",
        "list_empty": "Подписок пока нет.\nОтправьте <code>/start a15</code>, чтобы подписаться.",
        "list": "Ваши подписки:\n{items}",
        "stopped": "Вы отписались от <code>{code}</code>.",
        "stopped_all": "Все ваши подписки удалены.",
        "not_subbed": "Вы не подписаны на <code>{code}</code>.",
        "lang_set": "Язык выбран: русский.",
        "lang_usage": "Языки: /lang ar | en | ru",
        "unknown": "Команды бота:\n/start &lt;codename&gt; — подписка\n/stop &lt;codename&gt; — отписка\n/list — ваши подписки\n/lang ar|en|ru — язык",
        "latest": "Последнее в индексе: {date} — {rom} {version}",
        "no_builds": "Для этого устройства сегодня сборки нет.",
        "recovery": "recovery",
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
    """One build as a few short lines. Labels only differ per language."""
    labels = L[lang]
    device = escape(row.get("d") or row.get("c") or "")
    rom = escape(row.get("f") or row.get("r") or "")
    version = escape(row.get("v") or "")
    date = escape(row.get("b") or "")
    size = human_size(row.get("z"))
    url = row.get("u") or ""
    lines = ["\U0001F4F1 <b>%s</b>" % device]
    if rom or version:
        lines.append("\U0001F9E9 %s" % (" ".join(x for x in (rom, version) if x)).strip())
    meta = " · ".join(x for x in (date, size) if x)
    if meta:
        lines.append("\U0001F4C5 %s" % meta)
    if url:
        lines.append('⬇️ <a href="%s">%s</a>' % (escape(url), labels["download"]))
    if row.get("ri"):
        lines.append('🛠 <a href="%s">%s</a>' % (escape(row["ri"]), labels["recovery"]))
    return "\n".join(lines)


def new_build_message(code, rows, lang):
    """Arabic first, then English, then Russian, in one message."""
    blocks = []
    for lang_key in LANGS:
        head = "%s · <code>%s</code>" % (L[lang_key]["new_title"], escape(code))
        body = "\n\n".join(build_block(row, lang_key) for row in rows[:3])
        page = 'ℹ️ <a href="%s">%s</a>' % (escape(device_page(code)), L[lang_key]["page"])
        blocks.append(head + "\n" + body + "\n" + page)
    text = "\n\n· · ·\n\n".join(blocks)
    footer = "لإلغاء الاشتراك أرسل /stop\nUnsubscribe: /stop · Отписка: /stop"
    return text + "\n\n" + footer


# ------------------------------------------------------------- subscriptions

def subs_doc():
    doc = load(SUBS_PATH, None)
    if not isinstance(doc, dict) or "subs" not in doc:
        doc = {"version": 1, "subs": {}}
    return doc


def get_user(doc, chat_id):
    key = str(chat_id)
    user = doc["subs"].get(key)
    if not isinstance(user, dict):
        user = {"lang": "ar", "codes": []}
        doc["subs"][key] = user
    user.setdefault("lang", "ar")
    user.setdefault("codes", [])
    return user


def subscribers_of(doc, code, inactive=()):
    out = []
    inactive = set(str(x) for x in inactive)
    for chat_id, user in doc["subs"].items():
        if str(chat_id) in inactive:
            continue
        if not isinstance(user, dict):
            continue
        if user.get("active") is False:
            continue
        if code in (user.get("codes") or []):
            out.append((chat_id, user.get("lang") or "ar"))
    return out


# ------------------------------------------------------------- commands

def handle_update(update, index_cache):
    """Handle one Telegram update. Returns True when subs.json changed."""
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return False
    chat = msg.get("chat") or {}
    if (chat.get("type") or "private") != "private":
        return False
    chat_id = chat.get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text.startswith("/"):
        return False

    doc = subs_doc()
    user = get_user(doc, chat_id)
    lang = user.get("lang") or "ar"

    head, _, rest = text.partition(" ")
    head = head.split("@", 1)[0].lower()
    arg = rest.strip()
    changed = False
    reply = None

    if head == "/start":
        code = norm_code(arg)
        if not code:
            reply = t(lang, "welcome")
        else:
            if index_cache["data"] is None:
                index_cache["data"] = index_by_code(fetch_index())
            by_code = index_cache["data"]
            rows = by_code.get(code)
            if not rows:
                reply = t(lang, "bad_code", code=escape(code))
            elif code in user["codes"]:
                reply = t(lang, "already", code=escape(code))
            elif len(user["codes"]) >= MAX_SUBS_PER_USER:
                reply = t(lang, "limit", n=MAX_SUBS_PER_USER, code=escape(code))
            else:
                user["codes"].append(code)
                user["codes"] = sorted(set(user["codes"]))
                changed = True
                newest = rows[0]
                latest = t(lang, "latest", date=escape(newest.get("b") or "—"),
                           rom=escape(newest.get("f") or ""), version=escape(newest.get("v") or ""))
                reply = t(lang, "subscribed", device=escape(rows[0].get("d") or code),
                          code=escape(code), latest=latest)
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
            items = []
            for code in user["codes"]:
                name = code
                if index_cache["data"] is None:
                    try:
                        index_cache["data"] = index_by_code(fetch_index())
                    except Exception:  # noqa: BLE001
                        index_cache["data"] = {}
                rows = (index_cache["data"] or {}).get(code)
                if rows:
                    name = "%s (%s)" % (rows[0].get("d") or code, code)
                items.append("• " + escape(name))
            reply = t(lang, "list", items="\n".join(items))
    elif head == "/lang":
        want = (arg or "").strip().lower()
        if want in LANGS:
            user["lang"] = want
            changed = True
            reply = t(want, "lang_set")
        else:
            reply = t(lang, "lang_usage")
    elif head in ("/help", "/commands"):
        reply = t(lang, "unknown")
    else:
        reply = t(lang, "unknown")

    if changed:
        save(SUBS_PATH, doc)
    if reply:
        ok, err = send(chat_id, reply)
        if not ok:
            print("reply failed for %s: %s" % (chat_id, err), file=sys.stderr)
    return changed


def cmd_poll(seconds):
    offset = 0
    state = load(STATE_PATH, {})
    offset = int(state.get("tg_offset") or 0)
    index_cache = {"data": None}
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            res = api("getUpdates", {
                "offset": offset,
                "timeout": 25,
                "allowed_updates": ["message"],
            }, timeout=40)
        except Exception as exc:  # noqa: BLE001
            print("getUpdates failed: %s" % exc, file=sys.stderr)
            time.sleep(5)
            continue
        if not res.get("ok"):
            print("getUpdates error: %s" % (res.get("description") or res), file=sys.stderr)
            time.sleep(5)
            continue
        for update in res.get("result") or []:
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            try:
                handle_update(update, index_cache)
            except Exception as exc:  # noqa: BLE001
                print("update %s failed: %s" % (update.get("update_id"), exc), file=sys.stderr)
        if offset:
            state["tg_offset"] = offset
            save(STATE_PATH, state)
    return 0


# ------------------------------------------------------------- daily check

def cmd_check(dry_run=False):
    doc = subs_doc()
    state = load(BUILDS_PATH, {})
    codes_state = state.get("codes") or {}
    inactive = list(state.get("inactive") or [])

    wanted = set()
    for user in doc["subs"].values():
        if isinstance(user, dict) and user.get("active") is not False:
            wanted.update(user.get("codes") or [])
    if not wanted:
        state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        save(BUILDS_PATH, state)
        print("no subscribers, nothing to check")
        return 0

    data = fetch_index()
    by_code = index_by_code(data)
    sent = 0
    failures = []

    for code in sorted(wanted):
        rows = by_code.get(code) or []
        if not rows:
            continue
        sig = signature(rows)
        prev = codes_state.get(code)
        codes_state[code] = {
            "sig": sig,
            "seen": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "u": [r.get("u") for r in rows][:20],
        }
        if not prev:
            print("%s: first look, no notification" % code)
            continue
        if prev.get("sig") == sig:
            continue
        seen_urls = set(prev.get("u") or [])
        new_rows = [r for r in rows if (r.get("u") not in seen_urls)] or [rows[0]]
        for chat_id, lang in subscribers_of(doc, code, inactive):
            text = new_build_message(code, new_rows, lang)
            if dry_run:
                print("--- would send to %s (%s) ---\n%s" % (chat_id, lang, text))
                sent += 1
                continue
            ok, err = send(chat_id, text)
            if ok:
                sent += 1
                time.sleep(0.1)
            else:
                failures.append((chat_id, err))
                if "blocked" in err.lower() or "chat not found" in err.lower():
                    if str(chat_id) not in inactive:
                        inactive.append(str(chat_id))
                print("send to %s failed: %s" % (chat_id, err), file=sys.stderr)

    state["codes"] = codes_state
    state["inactive"] = sorted(set(inactive))
    state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state["index_generated"] = data.get("generated")
    save(BUILDS_PATH, state)
    print("checked %d codenames, %d messages, %d failures" % (len(wanted), sent, len(failures)))
    return 0


def cmd_render(code, lang="ar"):
    data = fetch_index()
    by_code = index_by_code(data)
    rows = by_code.get(code)
    if not rows:
        print("no rows for %s" % code, file=sys.stderr)
        return 1
    print(new_build_message(code, rows[:1], lang))
    return 0


def cmd_whoami():
    res = api("getMe")
    print(json.dumps(res, ensure_ascii=False))
    return 0


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    mode = argv[0]
    if mode == "poll":
        seconds = 240
        if "--seconds" in argv:
            seconds = int(argv[argv.index("--seconds") + 1])
        return cmd_poll(seconds)
    if mode == "check":
        return cmd_check(dry_run="--dry-run" in argv)
    if mode == "render":
        code = norm_code(argv[1] if len(argv) > 1 else "")
        lang = argv[2] if len(argv) > 2 else "ar"
        return cmd_render(code, lang)
    if mode == "whoami":
        return cmd_whoami()
    print("unknown mode %s" % mode, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
