#!/usr/bin/env python3
"""A local stand-in for the Telegram Bot API, for testing notify.py offline.

  GET  /bot<token>/getMe        -> a fake bot
  POST /bot<token>/getUpdates   -> queued updates from UPDATES_FILE, honouring offset
  POST /bot<token>/sendMessage  -> appended to SENT_FILE

UPDATES_FILE is a JSON list of update objects. SENT_FILE is where outgoing
messages land, as a JSON list of {chat_id, text, at}.
"""

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPDATES_FILE = os.environ.get("UPDATES_FILE", "/tmp/mock_updates.json")
SENT_FILE = os.environ.get("SENT_FILE", "/tmp/mock_sent.json")


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, ValueError):
        return default


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith("/getMe"):
            self._reply({"ok": True, "result": {
                "id": 123456789, "is_bot": True,
                "first_name": "Doctor Fix Pro Notify", "username": "doctorfixnotify_test_bot"}})
            return
        self._reply({"ok": False, "description": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        if self.path.endswith("/getUpdates"):
            offset = int(payload.get("offset") or 0)
            updates = read_json(UPDATES_FILE, [])
            pending = [u for u in updates if int(u.get("update_id", 0)) >= offset]
            self._reply({"ok": True, "result": pending})
            return
        if self.path.endswith("/sendMessage"):
            sent = read_json(SENT_FILE, [])
            chat_id = payload.get("chat_id")
            if chat_id == "blocked-chat":
                self._reply({"ok": False, "error_code": 403,
                             "description": "Forbidden: bot was blocked by the user"}, 403)
                return
            sent.append({
                "chat_id": chat_id,
                "text": payload.get("text"),
                "parse_mode": payload.get("parse_mode"),
            })
            write_json(SENT_FILE, sent)
            self._reply({"ok": True, "result": {"message_id": len(sent), "chat": {"id": chat_id}}})
            return
        self._reply({"ok": False, "description": "not found"}, 404)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8089
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
