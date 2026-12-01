#!/usr/bin/env python3
"""Telegram bot for Meteo Kuzatuv, run by GitHub Actions (long polling, no server).

It answers /start and any message with the project buttons, and keeps the chat menu
button pointing at the Mini App menu. The token comes from the TELEGRAM_BOT_TOKEN
environment variable and is never printed.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
if not TOKEN:
    print("TELEGRAM_BOT_TOKEN is empty", file=sys.stderr)
    sys.exit(1)

API = "https://api.telegram.org/bot%s/" % TOKEN
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "1800"))
MENU_URL = os.environ.get("MENU_URL", "https://nasriddinovx01-svg.github.io/Havo-sifati/menu/")

TEXT = (
    "🌦 *Meteo Kuzatuv*\n"
    "O‘zbekiston ob-havo va havo sifati.\n\n"
    "Kerakli loyihani tanlang:"
)
PROJECTS = [
    ("🌫️ Havo sifati", "https://nasriddinovx01-svg.github.io/Havo-sifati/"),
    ("🌧️ Yog‘in va qor", "https://nasriddinovx01-svg.github.io/Havo-sifati/yogin/"),
    ("☔ Yog‘in prognozi", "https://nasriddinovx01-svg.github.io/Yog-in-prognoz/"),
    ("🗓️ 3 kunlik yog‘in", "https://nasriddinovx01-svg.github.io/Yog-in-prognoz-3soat/"),
    ("🌡️ Harorat", "https://nasriddinovx01-svg.github.io/meteo-map/"),
    ("🌍 3D globus", "https://otabekvafoev92-del.github.io/ob-havo-ecmwf/"),
]
# buttons inside the message
KEYBOARD = {"inline_keyboard": [[{"text": t, "url": u}] for t, u in PROJECTS]}
# buttons that stay under the text field, two per row; they open the site inside Telegram
REPLY_KEYBOARD = {
    "keyboard": [[{"text": t, "web_app": {"url": u}} for t, u in PROJECTS[i:i + 2]]
                 for i in range(0, len(PROJECTS), 2)],
    "resize_keyboard": True, "is_persistent": True,
}


def call(method, payload=None, timeout=70):
    """Call one Bot API method. Returns the parsed answer, also for API errors."""
    body = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(API + method, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.load(e)
        except Exception:
            return {"ok": False, "description": "HTTP %s" % e.code}
    except Exception as e:  # network hiccup: the caller retries
        return {"ok": False, "description": str(e)}


def reply(chat_id, text=None):
    # the lasting buttons under the text field
    r = call("sendMessage", {"chat_id": chat_id, "text": text or TEXT,
                             "parse_mode": "Markdown", "reply_markup": REPLY_KEYBOARD})
    print("  reply ->", r.get("ok"), r.get("description", ""))
    # the same links as buttons inside a message
    call("sendMessage", {"chat_id": chat_id, "text": "Quyidagi tugmalardan ham ochishingiz mumkin:",
                         "reply_markup": KEYBOARD})


def main():
    me = call("getMe")
    if not me.get("ok"):
        print("getMe failed:", me.get("description"), file=sys.stderr)
        return 1
    print("bot:", me["result"].get("username"))

    call("deleteWebhook", {"drop_pending_updates": False})
    call("setMyCommands", {"commands": [
        {"command": "start", "description": "Loyihalar ro‘yxati"},
        {"command": "id", "description": "Shu chat raqamini ko‘rsatish"},
    ]})
    # no Mini App button on the left of the text field: keep Telegram's own command menu
    call("setChatMenuButton", {"menu_button": {"type": "commands"}})

    end = time.time() + RUN_SECONDS
    offset = None
    while time.time() < end:
        left = max(1, min(50, int(end - time.time())))
        payload = {"timeout": left, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        r = call("getUpdates", payload, timeout=left + 20)
        if not r.get("ok"):
            print("getUpdates:", r.get("description"))
            time.sleep(5)
            continue
        for u in r.get("result", []):
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            chat = msg.get("chat") or {}
            if not chat.get("id"):
                continue
            print("message from chat", chat.get("id"), chat.get("type"),
                  chat.get("username") or chat.get("title") or "")
            if (msg.get("text") or "").strip().lower().startswith("/id"):
                reply(chat["id"], "Shu chatning raqami: `%s`\n"
                                  "Uni GitHub'dagi TELEGRAM_CHAT_ID sirida ishlating." % chat["id"])
            else:
                reply(chat["id"])
    print("polling window finished")
    return 0


if __name__ == "__main__":
    sys.exit(main())
