#!/usr/bin/env python3
"""Video repodagi TAYYOR (musiqali) yog'in va harorat MP4 larini Telegram kanalga yuboradi (09:00/09:05 va 15:00/15:05, Toshkent).
Videoni o'zi tayyorlamaydi: brauzer ham, Playwright ham kerak emas. Audiosiz video HECH QACHON yuborilmaydi."""
import json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone

SITE = "https://nasriddinovx01-svg.github.io/Yog-in-prognozi/"  # "Xaritani ochish" tugmasi uchun
VIDEO_BASE = os.environ.get("VIDEO_BASE", "https://raw.githubusercontent.com/nasriddinovx01-svg/Yog-in-prognozi/videos/").strip()
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT = os.environ.get("CHAT", "").strip() or "@kuzatuv_meteo"  # air_alert.py bilan bir xil kanal (secret kerak emas)
DRY = os.environ.get("DRY_RUN") == "true"  # sinov: videolar yuklab tekshiriladi, yuborilmaydi
TK = timezone(timedelta(hours=5))

NOTE = ("Eslatma: ushbu prognozlar norasmiy bo'lib, xalqaro modellarning umumiy xulosasi asosida tuzilgan.\n"
        "Aniq va rasmiy ma'lumotlarni olish uchun O'zgidrometga murojaat qilishingiz mumkin.")


def fetch(name):
    with urllib.request.urlopen(f"{VIDEO_BASE}{name}?v={int(time.time())}", timeout=120) as r:
        return r.read()


def fresh_meta(slot):
    """Bugun slot soatidan (08 yoki 14) keyin tayyorlangan videolar meta.json da paydo bo'lishini kutadi (ko'pi bilan 40 daqiqa)."""
    since = datetime.now(TK).replace(hour=slot, minute=0, second=0, microsecond=0).timestamp() * 1000
    for _ in range(21):
        try:
            m = json.loads(fetch("meta.json"))
            if DRY or min(m["yogin"]["saved"], m["harorat"]["saved"]) >= since:
                return m
        except Exception as e:
            print("meta.json o'qilmadi:", type(e).__name__, flush=True)
        print("Bugungi video hali tayyor emas, kutyapman...", flush=True)
        time.sleep(120)
    sys.exit("Bugungi video tayyorlanmagan, hech narsa yuborilmadi")


def download(info, kind):
    """Videoni yuklaydi va tekshiradi: hajmi meta bilan mos, ichida AAC audio bor."""
    if not info.get("audio"):
        sys.exit(f"{kind}: meta.json da audio belgisi yo'q, yuborilmadi")
    data = fetch(info["file"])
    if len(data) != info["size"]:
        sys.exit(f"{kind}: fayl to'liq emas ({len(data)} != {info['size']}), yuborilmadi")
    if b"mp4a" not in data or b"avc1" not in data:
        sys.exit(f"{kind}: videoda audio yoki video trek yo'q, yuborilmadi")
    if len(data) > 49 * 1048576:
        sys.exit(f"{kind}: video 50 MB cheklovidan katta")
    path = f"{kind}.mp4"
    with open(path, "wb") as f:
        f.write(data)
    print(f"{path}: {len(data) / 1048576:.1f} MB, audio bor", flush=True)
    return path


def send(path, title):
    import requests
    try:
        with open(path, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendVideo", timeout=300,
                              data={"chat_id": CHAT, "caption": f"{title}\n\n{NOTE}",
                                    "reply_markup": json.dumps({"inline_keyboard": [[{"text": "🗺 Xaritani ochish", "url": SITE}]]}),
                                    "supports_streaming": "true", "width": 1080, "height": 1350},
                              files={"video": f}).json()
    except Exception as e:
        sys.exit(f"Yuborishda xato: {type(e).__name__}")  # token logga chiqmasin
    if not r.get("ok"):
        sys.exit(f"Telegram: {r.get('description')}")
    print("Yuborildi:", path, flush=True)


def wait_until(hour, minute):
    now = datetime.now(TK)
    seconds = (now.replace(hour=hour, minute=minute, second=0, microsecond=0) - now).total_seconds()
    if seconds > 0 and os.environ.get("NO_WAIT") != "true":
        time.sleep(seconds)


def main():
    if not DRY and not TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN yo'q")
    slot = 8 if datetime.now(TK).hour < 14 else 14  # ertalabki yoki kunduzgi yuborish
    meta = fresh_meta(slot)
    rain = meta.get("rain", False)
    print("Yog'in bor:", rain, flush=True)
    videos = {}
    if rain or DRY:
        videos["yogin"] = download(meta["yogin"], "yogin")
    videos["harorat"] = download(meta["harorat"], "harorat")
    if DRY:
        return
    wait_until(slot + 1, 0)
    first = None
    if "yogin" in videos and rain:
        send(videos["yogin"], "🌧 O‘zbekiston bo‘yicha 3 kunlik yog‘in prognozi")
        first = time.time()
    wait_until(slot + 1, 5)
    if first and os.environ.get("NO_WAIT") != "true":
        time.sleep(max(0, first + 300 - time.time()))  # kechiksa ham orada 5 daqiqa
    send(videos["harorat"], "🌡 O‘zbekiston bo‘yicha 3 kunlik harorat prognozi")


if __name__ == "__main__":
    main()
