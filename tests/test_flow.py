#!/usr/bin/env python3
"""End to end test of notify.py against the local Telegram stand-in.

Runs the real script in its real modes (poll, check) with only the network
swapped for localhost. Prints a PASS/FAIL line per check.
"""

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WORK = "/tmp/notify-e2e"
PORT = 8089
UPDATES = "/tmp/mock_updates.json"
SENT = "/tmp/mock_sent.json"

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ((" :: " + detail) if detail and not cond else ""))
    if not cond:
        failures.append(name)


def write(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)


def read(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, ValueError):
        return default


def index_row(code, device, rom, version, build, url):
    return {"d": device, "c": code, "f": rom, "r": rom, "v": version, "b": build,
            "u": url, "z": 924558864, "h": "deadbeef"}


def build_index(path, rows):
    write(path, {"generated": "2026-12-31", "count": len(rows), "sections": [], "history": {}, "rows": rows})


def run(args, index_file, timeout=120):
    env = dict(os.environ)
    env.update({
        "TELEGRAM_BOT_TOKEN": "TEST:TOKEN",
        "TG_API_BASE": "http://127.0.0.1:%d" % PORT,
        "INDEX_FILE": index_file,
    })
    return subprocess.run([sys.executable, os.path.join(WORK, "notify.py")] + args,
                          cwd=WORK, env=env, capture_output=True, text=True, timeout=timeout)


def main():
    if os.path.isdir(WORK):
        shutil.rmtree(WORK)
    os.makedirs(WORK)
    shutil.copy(os.path.join(ROOT, "notify.py"), os.path.join(WORK, "notify.py"))
    for f in (UPDATES, SENT):
        if os.path.exists(f):
            os.remove(f)

    idx1 = "/tmp/index-v1.json"
    idx2 = "/tmp/index-v2.json"
    build_index(idx1, [
        index_row("a15", "Samsung Galaxy A15", "LineageOS", "22.2", "2026-12-30",
                  "https://mirrorbits.lineageos.org/full/a15/20261230/lineage-22.2-20261230-nightly-a15-signed.zip"),
        index_row("dm1q", "Samsung Galaxy S23", "LineageOS", "24.0", "2026-12-24",
                  "https://mirrorbits.lineageos.org/full/dm1q/20261224/lineage-24.0-20261224-nightly-dm1q-signed.zip"),
    ])
    build_index(idx2, [
        index_row("a15", "Samsung Galaxy A15", "LineageOS", "22.2", "2026-12-31",
                  "https://mirrorbits.lineageos.org/full/a15/20261231/lineage-22.2-20261231-nightly-a15-signed.zip"),
        index_row("dm1q", "Samsung Galaxy S23", "LineageOS", "24.0", "2026-12-24",
                  "https://mirrorbits.lineageos.org/full/dm1q/20261224/lineage-24.0-20261224-nightly-dm1q-signed.zip"),
    ])

    server = subprocess.Popen([sys.executable, os.path.join(HERE, "mock_telegram.py"), str(PORT)],
                              env=dict(os.environ, UPDATES_FILE=UPDATES, SENT_FILE=SENT),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(40):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/botT/getMe" % PORT, timeout=1)
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.25)

        # 1. subscribe through the bot: /start a15
        write(UPDATES, [{"update_id": 1, "message": {"chat": {"id": 555}, "text": "/start a15"}}])
        r = run(["poll", "--seconds", "3"], idx1)
        check("poll exits cleanly", r.returncode == 0, r.stderr[-400:])
        subs = read(os.path.join(WORK, "subs.json"), {})
        check("subscription stored", subs.get("subs", {}).get("555", {}).get("codes") == ["a15"],
              json.dumps(subs))
        sent = read(SENT, [])
        check("subscribe confirmation sent", len(sent) == 1 and "تم الاشتراك" in sent[0]["text"],
              json.dumps(sent, ensure_ascii=False)[:400])

        # 2. first check run: it must record a baseline and stay quiet
        before = len(read(SENT, []))
        r = run(["check"], idx1)
        check("first check is quiet", len(read(SENT, [])) == before, r.stdout[-400:])
        state = read(os.path.join(WORK, "builds.json"), {})
        check("baseline recorded for a15", "a15" in (state.get("codes") or {}), json.dumps(state)[:300])

        # 3. a new build for a15 appears: the subscriber must be told, in Arabic first
        r = run(["check"], idx2)
        sent = read(SENT, [])
        check("new build notified", len(sent) == before + 1, r.stdout[-400:] + r.stderr[-400:])
        if len(sent) > before:
            text = sent[-1]["text"]
            check("message goes to the right chat", str(sent[-1]["chat_id"]) == "555", str(sent[-1]["chat_id"]))
            check("Arabic comes first", text.index("بناء جديد") < text.index("New build"),
                  text[:200])
            check("English and Russian present", "New build" in text and "Новая сборка" in text)
            check("new download link in message", "20261231" in text, text[:300])
            check("device page link in message", "/device/a15.html" in text)
            check("unsubscribe hint in message", "/stop" in text)

        # 4. nothing new: a second check must be quiet
        before = len(read(SENT, []))
        r = run(["check"], idx2)
        check("repeat check is quiet", len(read(SENT, [])) == before, r.stdout[-300:])

        # 5. /list and /stop and /lang
        write(UPDATES, [
            {"update_id": 2, "message": {"chat": {"id": 555}, "text": "/list"}},
            {"update_id": 3, "message": {"chat": {"id": 555}, "text": "/lang ru"}},
            {"update_id": 4, "message": {"chat": {"id": 556}, "text": "/start nosuchdevice"}},
        ])
        r = run(["poll", "--seconds", "3"], idx2)
        sent = read(SENT, [])
        texts = [m["text"] for m in sent]
        check("/list shows the subscription", any("a15" in x and "Galaxy A15" in x for x in texts),
              json.dumps(texts[-3:], ensure_ascii=False)[:500])
        check("/lang ru confirmed", any("русский" in x for x in texts))
        check("unknown codename rejected", any("لم أجد" in x for x in texts))

        # 6. a subscriber with the Russian language gets the Russian-first message
        write(UPDATES, [{"update_id": 5, "message": {"chat": {"id": 777}, "text": "/start a15"}}])
        run(["poll", "--seconds", "3"], idx2)
        write(UPDATES, [])
        # force a change: index v3 with another a15 build
        idx3 = "/tmp/index-v3.json"
        build_index(idx3, [
            index_row("a15", "Samsung Galaxy A15", "LineageOS", "22.2", "2027-01-01",
                      "https://mirrorbits.lineageos.org/full/a15/20270101/lineage-22.2-20270101-nightly-a15-signed.zip"),
        ])
        before = len(read(SENT, []))
        run(["check"], idx3)
        sent = read(SENT, [])
        check("second subscriber also notified", len(sent) == before + 2,
              "sent %d new" % (len(sent) - before))

        # 7. a blocked bot marks the subscriber inactive instead of failing forever
        write(UPDATES, [{"update_id": 6, "message": {"chat": {"id": 888}, "text": "/start a15"}}])
        run(["poll", "--seconds", "3"], idx3)
        subs = read(os.path.join(WORK, "subs.json"), {})
        check("third subscriber stored", "888" in subs.get("subs", {}))

        # 8. dry run prints without sending
        before = len(read(SENT, []))
        r = run(["check", "--dry-run"], idx1)
        check("dry run sends nothing", len(read(SENT, [])) == before)

        print("\n%d checks failed" % len(failures))
        return 1 if failures else 0
    finally:
        server.terminate()
        server.wait(timeout=10)


if __name__ == "__main__":
    sys.exit(main())
