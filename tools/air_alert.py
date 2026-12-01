#!/usr/bin/env python3
"""Watches PM2.5 over Uzbekistan (AQICN) and posts a readable warning to the channel
when stations go above the national limit. Same data and the same scale as the map at
https://nasriddinovx01-svg.github.io/Havo-sifati/ .

Environment: TELEGRAM_BOT_TOKEN, CHAT (channel), AQICN_TOKEN, STATE_IN, STATE_OUT.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

AQICN = os.environ.get("AQICN_TOKEN", "a4f92ded2a197329c9ac064ca1aa69b60b9ffef7")
TG = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT = os.environ.get("CHAT", "@kuzatuv_meteo")
PANEL = os.environ.get("PANEL_LINK", "https://t.me/OsmonMeteokuzatuvBot/panel")
STATE_IN = os.environ.get("STATE_IN", "state.json")
STATE_OUT = os.environ.get("STATE_OUT", "state_out.json")
DRY_RUN = os.environ.get("DRY_RUN", "") == "true"

NORM = 60.0          # the limit O'zgidromet uses (ЎЕМ), µg/m³
ALERT_FROM = 61.0    # post only above the limit
COOLDOWN_H = 6.0     # do not repeat the same level more often than this
MAX_AGE_H = 12.0     # ignore readings older than this
TASHKENT = timezone(timedelta(hours=5))

# PM2.5 scale of the site: upper edge, emoji, name
BANDS = [(35, "🟢", "Yaxshi"), (60, "🟡", "O‘rtacha"), (120, "🟠", "Sezgirlar uchun zararli"),
         (180, "🔴", "Zararli"), (300, "🟣", "Juda zararli"), (10 ** 9, "🟤", "Xavfli")]
# US EPA breakpoints, used backwards to turn an AQI back into µg/m³
BP25 = [(0, 12, 0, 50), (12.1, 35.4, 51, 100), (35.5, 55.4, 101, 150), (55.5, 150.4, 151, 200),
        (150.5, 250.4, 201, 300), (250.5, 350.4, 301, 400), (350.5, 500.4, 401, 500)]
# Uzbekistan, split into tiles so one request does not hit the station limit
LAT0, LON0, LAT1, LON1 = 37.1, 55.9, 45.6, 73.2
NEAR_KM = 70.0   # a station further than this from any town below is not ours

# Towns of Uzbekistan: (town, region, lat, lon). A station is named after the nearest one,
# so the post reads in Uzbek wherever the station's own name comes from.
TOWNS = [
    ("Nukus", "Qoraqalpog‘iston", 42.46, 59.61), ("Mo‘ynoq", "Qoraqalpog‘iston", 43.77, 59.02),
    ("Xo‘jayli", "Qoraqalpog‘iston", 42.40, 59.45), ("Qo‘ng‘irot", "Qoraqalpog‘iston", 43.05, 58.90),
    ("Beruniy", "Qoraqalpog‘iston", 41.69, 60.75), ("To‘rtko‘l", "Qoraqalpog‘iston", 41.55, 61.00),
    ("Urganch", "Xorazm", 41.55, 60.63), ("Xiva", "Xorazm", 41.38, 60.36),
    ("Buxoro", "Buxoro", 39.77, 64.42), ("G‘ijduvon", "Buxoro", 40.10, 64.68),
    ("Kogon", "Buxoro", 39.72, 64.55), ("Olot", "Buxoro", 39.42, 63.66),
    ("Navoiy", "Navoiy", 40.10, 65.37), ("Zarafshon", "Navoiy", 41.58, 64.20),
    ("Uchquduq", "Navoiy", 42.15, 63.56),
    ("Samarqand", "Samarqand", 39.65, 66.96), ("Kattaqo‘rg‘on", "Samarqand", 39.90, 66.26),
    ("Urgut", "Samarqand", 39.40, 67.24),
    ("Jizzax", "Jizzax", 40.12, 67.84), ("G‘allaorol", "Jizzax", 40.03, 67.60),
    ("Guliston", "Sirdaryo", 40.49, 68.78), ("Yangiyer", "Sirdaryo", 40.27, 68.80),
    ("Shirin", "Sirdaryo", 40.23, 69.09),
    ("Toshkent", "Toshkent shahri", 41.31, 69.24),
    ("Nurafshon", "Toshkent viloyati", 41.04, 69.35), ("Chirchiq", "Toshkent viloyati", 41.47, 69.58),
    ("Angren", "Toshkent viloyati", 41.02, 70.14), ("Olmaliq", "Toshkent viloyati", 40.84, 69.60),
    ("Bekobod", "Toshkent viloyati", 40.22, 69.27), ("Yangiyo‘l", "Toshkent viloyati", 41.11, 69.05),
    ("G‘azalkent", "Toshkent viloyati", 41.55, 69.77),
    ("Farg‘ona", "Farg‘ona", 40.39, 71.78), ("Qo‘qon", "Farg‘ona", 40.52, 70.94),
    ("Marg‘ilon", "Farg‘ona", 40.47, 71.72), ("Quvasoy", "Farg‘ona", 40.30, 71.97),
    ("Andijon", "Andijon", 40.78, 72.34), ("Asaka", "Andijon", 40.64, 72.24),
    ("Xonobod", "Andijon", 40.81, 72.97),
    ("Namangan", "Namangan", 40.99, 71.67), ("Chust", "Namangan", 41.00, 71.24),
    ("Uchqo‘rg‘on", "Namangan", 41.11, 72.07),
    ("Qarshi", "Qashqadaryo", 38.86, 65.79), ("Shahrisabz", "Qashqadaryo", 39.06, 66.83),
    ("Muborak", "Qashqadaryo", 39.25, 65.15), ("G‘uzor", "Qashqadaryo", 38.62, 66.25),
    ("Termiz", "Surxondaryo", 37.22, 67.28), ("Denov", "Surxondaryo", 38.27, 67.89),
    ("Sherobod", "Surxondaryo", 37.67, 67.00), ("Boysun", "Surxondaryo", 38.21, 67.20),
]
# towns just across the border that sit close to one of ours
FOREIGN = ("xujand", "khujand", "khudzhand", "худжанд", "хучанд", "dushanbe", "душанбе",
           "shymkent", "чимкент", "шымкент", "turkistan", "bishkek", "almaty")
# letters that exist in Kazakh and Kyrgyz but not in Uzbek Cyrillic (ғ, қ, ҳ, ў are Uzbek)
KZ_LETTERS = set("әңөұүі")


def km(lat1, lon1, lat2, lon2):
    from math import radians, sin, cos, asin, sqrt
    dlat, dlon = radians(lat2 - lat1), radians(lon2 - lon1)
    a = sin(dlat / 2) ** 2 + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2
    return 2 * 6371 * asin(sqrt(a))


NEIGHBOURS = ("tajikistan", "kazakhstan", "kyrgyzstan", "turkmenistan", "afghanistan")
# towns over the border that sit close to ours: (lat0, lat1, lon0, lon1)
FOREIGN_BOXES = [(40.15, 40.45, 69.45, 69.90),   # Xo‘jand, Tojikiston
                 (38.40, 38.75, 68.60, 69.00)]   # Dushanbe
# the station's own name, when it already names one of our towns
ALIASES = {"фарғона": "Farg‘ona", "фергана": "Farg‘ona", "андижон": "Andijon",
           "андижан": "Andijon", "наманган": "Namangan", "бухоро": "Buxoro",
           "бухара": "Buxoro", "карши": "Qarshi", "қарши": "Qarshi",
           "самарканд": "Samarqand", "самарқанд": "Samarqand", "джизак": "Jizzax",
           "жиззах": "Jizzax", "гулистан": "Guliston", "гулистон": "Guliston",
           "ургенч": "Urganch", "урганч": "Urganch", "термез": "Termiz",
           "термиз": "Termiz", "нурафшон": "Nurafshon", "каракалпакстан": "Nukus",
           "нукус": "Nukus", "navoiy": "Navoiy", "навои": "Navoiy"}


def country_of(url):
    """What the station's AQICN page address says: 'uzbekistan', a neighbour, or nothing."""
    low = (url or "").lower()
    if "uzbekistan" in low:
        return "uzbekistan"
    for c in NEIGHBOURS:
        if c in low:
            return c
    return ""


def place(lat, lon, raw_name, url=""):
    """The nearest town of Uzbekistan, or None when the station is not ours."""
    country = country_of(url)
    if country in NEIGHBOURS:
        return None
    low = raw_name.lower()
    if any(f in low for f in FOREIGN) or (KZ_LETTERS & set(low)):
        return None
    if country != "uzbekistan":
        for la0, la1, lo0, lo1 in FOREIGN_BOXES:
            if la0 <= lat <= la1 and lo0 <= lon <= lo1:
                return None

    best, best_d = None, 1e9
    for town, region, tlat, tlon in TOWNS:
        d = km(lat, lon, tlat, tlon)
        if d < best_d:
            best, best_d = (town, region), d
    if best_d > NEAR_KM:
        return None

    # when the station names one of our towns itself, trust that name
    for key, town in ALIASES.items():
        if key in low:
            for t, region, _, _ in TOWNS:
                if t == town:
                    return (t, region)
    return best


def band(v):
    for top, emoji, name in BANDS:
        if v <= top:
            return emoji, name
    return BANDS[-1][1], BANDS[-1][2]


def to_conc(aqi):
    """AQI -> µg/m³."""
    try:
        aqi = float(aqi)
    except (TypeError, ValueError):
        return None
    for cl, ch, al, ah in BP25:
        if aqi <= ah:
            return round(cl + (aqi - al) * (ch - cl) / (ah - al), 1)
    return None


def get(url, timeout=25):
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return json.load(r)
        except Exception as e:
            print("  request failed:", e, file=sys.stderr)
            time.sleep(3 * (attempt + 1))
    return {}


def api(path):
    sep = "&" if "?" in path else "?"
    return get("https://api.waqi.info" + path + sep + "token=" + AQICN)


def collect():
    """Every station inside Uzbekistan, with its PM2.5 in µg/m³."""
    found = {}
    rows, cols = 4, 6
    for i in range(rows):
        for j in range(cols):
            la0 = LAT0 + (LAT1 - LAT0) * i / rows
            la1 = LAT0 + (LAT1 - LAT0) * (i + 1) / rows
            lo0 = LON0 + (LON1 - LON0) * j / cols
            lo1 = LON0 + (LON1 - LON0) * (j + 1) / cols
            j_ = api("/map/bounds/?networks=all&latlng=%.3f,%.3f,%.3f,%.3f" % (la0, lo0, la1, lo1))
            if j_.get("status") != "ok":
                continue
            for s in j_.get("data", []):
                uid = s.get("uid")
                if uid is not None and uid not in found:
                    found[uid] = s
    print("stations found:", len(found))

    out = []
    for uid, s in found.items():
        d = api("/feed/@%s/" % uid).get("data")
        if not isinstance(d, dict):
            continue
        iaqi = d.get("iaqi") or {}
        pm = to_conc((iaqi.get("pm25") or {}).get("v"))
        if pm is None and d.get("dominentpol") == "pm25":
            pm = to_conc(d.get("aqi"))
        if pm is None:
            continue
        iso = (d.get("time") or {}).get("iso") or ""
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 3600
        except Exception:
            age = 0.0
        if age > MAX_AGE_H:
            continue
        geo = (d.get("city") or {}).get("geo") or [None, None]
        try:
            lat, lon = float(geo[0]), float(geo[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not (LAT0 <= lat <= LAT1 and LON0 <= lon <= LON1):
            continue
        city = d.get("city") or {}
        raw = (city.get("name") or "").split(",")[0].strip()
        url = city.get("url") or ""
        p = place(lat, lon, raw, url)
        if p is None:
            print("  skipped (%s): %s" % (country_of(url) or "far from our towns", raw))
            continue
        print("  %s (%s) <- %s" % (p[0], p[1], raw))
        out.append({"town": p[0], "region": p[1], "pm": pm})

    # one line per town: keep its worst reading
    best = {}
    for s in out:
        if s["town"] not in best or s["pm"] > best[s["town"]]["pm"]:
            best[s["town"]] = s
    return list(best.values())


def compose(bad, total):
    now = datetime.now(TASHKENT).strftime("%H:%M")
    worst = bad[0]
    head = ("⚠️ <b>Havo ifloslanishi kuzatilmoqda</b>\n"
            "Soat %s holatiga ko‘ra quyidagi hududlarda PM2.5 me’yordan oshdi:\n\n" % now)
    lines = []
    for s in bad[:10]:
        emoji, name = band(s["pm"])
        lines.append("%s <b>%s</b> (%s) — %.0f µg/m³, me’yordan %.1f baravar yuqori · %s"
                     % (emoji, s["town"], s["region"], s["pm"], s["pm"] / NORM, name))
    tail = ("\n\nℹ️ Chegaraviy me’yor (ЎЕМ) — <b>60 µg/m³</b>. Jami %d ta hudud kuzatilmoqda.\n"
            "🏠 Tavsiya: derazalarni yopiq tuting, ko‘chada niqob taqing, "
            "tashqarida jismoniy mashqlardan saqlaning.\n\n"
            "<i>Manba: AQICN. Bu O‘zgidrometning rasmiy bahosi emas.</i>" % total)
    return head + "\n".join(lines) + tail, worst


def send(text):
    body = json.dumps({
        "chat_id": CHAT, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {"inline_keyboard": [[
            {"text": "🌫 Havo sifati xaritasi", "url": PANEL}]]},
    }).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % TG, data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            print("sent:", json.load(r).get("ok"))
            return True
    except urllib.error.HTTPError as e:
        print("telegram error:", e.read().decode()[:300], file=sys.stderr)
    except Exception as e:
        print("telegram error:", e, file=sys.stderr)
    return False


def main():
    state = {}
    if os.path.exists(STATE_IN):
        try:
            state = json.load(open(STATE_IN))
        except Exception:
            pass

    stations = collect()
    print("with PM2.5:", len(stations))
    if not stations:
        print("no readings, nothing to do")
        return 0

    bad = sorted([s for s in stations if s["pm"] >= ALERT_FROM], key=lambda s: -s["pm"])
    if not bad:
        print("everything within the limit")
        state["clear_since"] = datetime.now(timezone.utc).isoformat()
        json.dump(state, open(STATE_OUT, "w"))
        return 0

    text, worst = compose(bad, len(stations))
    level = band(worst["pm"])[1]

    last = state.get("last_sent_at")
    hours = 999.0
    if last:
        try:
            hours = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() / 3600
        except Exception:
            pass
    worse = level != state.get("last_level")
    if hours < COOLDOWN_H and not worse:
        print("posted %.1f h ago at the same level (%s), staying quiet" % (hours, level))
        json.dump(state, open(STATE_OUT, "w"))
        return 0

    print(text)
    if DRY_RUN:
        print("dry run: nothing sent")
        return 0
    if send(text):
        state["last_sent_at"] = datetime.now(timezone.utc).isoformat()
        state["last_level"] = level
        state["last_worst"] = worst["pm"]
    json.dump(state, open(STATE_OUT, "w"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
