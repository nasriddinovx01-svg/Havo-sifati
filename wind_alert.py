#!/usr/bin/env python3
"""Reads the ready forecast of the wind map (wind.json) and warns the channel in advance
about strong gusts,
with the PNG that the map itself draws. Same threshold, interpolation and 12-hour windows as index.html.

Environment: TELEGRAM_BOT_TOKEN, CHAT, WIND_BASE (folder or site URL that holds index.html,
wind.json and districts.json), WIND_PANEL (button link), STATE_IN, STATE_OUT, DRY_RUN.
"""
import functools
import http.server
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

TG = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT = os.environ.get("CHAT") or "@kuzatuv_meteo"
BASE = (os.environ.get("WIND_BASE") or ".").rstrip("/")
PANEL = os.environ.get("WIND_PANEL", "").strip()
STATE_IN = os.environ.get("STATE_IN", "wind_state.json")
STATE_OUT = os.environ.get("STATE_OUT", "wind_state_out.json")
DRY_RUN = os.environ.get("DRY_RUN", "") == "true"

LEAD = 6 * 3600               # announce the next 12-hour window 6 hours in advance
TOP = 5                       # districts named per region
CAPTION_MAX = 1024            # Telegram limit for a photo caption
BANDS = [(15, "🟡"), (18, "🟠"), (21, "🔴"), (25, "🟣"), (30, "🟤")]  # STRONG in index.html
MIN = BANDS[0][0]
TASHKENT = timezone(timedelta(hours=5))
MONTHS = ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust",
          "sentyabr", "oktyabr", "noyabr", "dekabr"]
KEYS = ["name_uz", "name:uz", "ADM2_UZ", "district", "name", "NAME_2", "ADM2_EN", "shapeName"]


# headline and advice for each band, in the order of BANDS
ADVICE = [
    ("🌬 Shamol kuchayishi mumkin",
     "Balkon va hovlidagi yengil buyumlarni yig‘ishtirib qo‘ying. Yo‘lda chang ko‘tarilishi "
     "mumkin, biroz ehtiyot bo‘ling."),
    ("💨 Kuchli shamol kutilmoqda",
     "Deraza va eshiklarni yaxshilab yoping. Daraxt va reklama taxtalari ostida turmang, "
     "mashinani ulardan uzoqroqqa qo‘ying."),
    ("⚠️ Juda kuchli shamol kutilmoqda",
     "Imkon bo‘lsa, ko‘chaga kamroq chiqing. Tom, so‘ri va issiqxona qoplamalarini mahkamlang, "
     "balandlikdagi ishlarni keyinga qoldiring."),
    ("⚠️ Xavfli shamol kutilmoqda",
     "Zarurat bo‘lmasa, uydan chiqmang va safarni keyinga qoldiring. Derazalardan uzoqroq "
     "turing, bolalarni tashqariga chiqarmang."),
    ("🚨 O‘ta xavfli shamol kutilmoqda",
     "Bino ichida, derazasiz xona yoki yo‘lakda bo‘ling. Uzilgan simlarga yaqinlashmang. "
     "Xavf tug‘ilsa, 112 ga qo‘ng‘iroq qiling."),
]


def note(msg, kind="notice"):
    """Shown on the run's summary page in GitHub, so the outcome is visible without the log."""
    print("::%s title=wind-alert::%s" % (kind, msg), flush=True)


def level(v):
    """Index of the colour band, -1 below the threshold."""
    return sum(v >= edge for edge, _ in BANDS) - 1


def load(name):
    for path in (name, "data/" + name):
        src = BASE + "/" + path
        for attempt in range(3):
            try:
                if src.startswith("http"):
                    with urllib.request.urlopen(src + "?t=%d" % time.time(), timeout=60) as r:
                        return json.load(r)
                with open(src, encoding="utf-8") as f:
                    return json.load(f)
            except (FileNotFoundError, urllib.error.HTTPError):
                break
            except Exception as e:
                print("  cannot read %s: %s" % (src, e), file=sys.stderr)
                time.sleep(3 * (attempt + 1))
    raise SystemExit("cannot load %s from %s" % (name, BASE))


def polygons(f):
    g = f["geometry"]
    if g["type"] == "Polygon":
        return [g["coordinates"]]
    return g["coordinates"] if g["type"] == "MultiPolygon" else []


def inside(lon, lat, polys):
    c = False
    for poly in polys:
        for ring in poly:
            for p, q in zip(ring, ring[-1:] + ring[:-1]):
                if (p[1] > lat) != (q[1] > lat) and \
                        lon < (q[0] - p[0]) * (lat - p[1]) / (q[1] - p[1]) + p[0]:
                    c = not c
    return c


def samples(polys):
    """Points inside a district every 0.05 degrees, plus its border."""
    border = [(p[0], p[1]) for poly in polys for p in poly[0]]
    xs, ys = [p[0] for p in border], [p[1] for p in border]
    pts, lat = list(border), min(ys)
    while lat <= max(ys):
        lon = min(xs)
        while lon <= max(xs):
            if inside(lon, lat, polys):
                pts.append((lon, lat))
            lon += 0.05
        lat += 0.05
    return pts


def weights(t):
    t2, t3 = t * t, t * t * t
    return (-.5 * t3 + t2 - .5 * t, 1.5 * t3 - 2.5 * t2 + 1,
            -1.5 * t3 + 2 * t2 + .5 * t, .5 * t3 - .5 * t2)


def at(lat, lon, grid, frame):
    """Limited bicubic interpolation, the same as at() in index.html."""
    ny, nx = grid["ny"], grid["nx"]
    gy, gx = (lat - grid["s"]) / grid["step"], (lon - grid["w"]) / grid["step"]
    if gx < 0 or gy < 0 or gx > nx - 1 or gy > ny - 1:
        return None
    x0, y0 = min(int(gx), nx - 2), min(int(gy), ny - 2)

    def val(y, x):
        return frame[max(0, min(ny - 1, y)) * nx + max(0, min(nx - 1, x))]

    c = [val(y0, x0), val(y0, x0 + 1), val(y0 + 1, x0), val(y0 + 1, x0 + 1)]
    if None in c:
        return None
    wx, wy = weights(gx - x0), weights(gy - y0)
    out = 0.0
    for j in range(4):
        for i in range(4):
            v = val(y0 + j - 1, x0 + i - 1)
            out += (c[0] if v is None else v) * wx[i] * wy[j]
    return max(min(c), min(max(c), out))


def windows(data, now):
    """[(start, gust maximum per grid node)] for the one 00-12 / 12-00 Tashkent window to announce.
    The 05:30 and 17:30 runs see the next window 6.5 hours ahead, the 11:30 and 23:30 runs check it
    again just before it starts."""
    half, offset = 12 * 3600, 5 * 3600
    # Select the first Tashkent 00:00/12:00 window that starts at least
    # LEAD hours after the actual run time. Never start from an old model frame.
    target = now + LEAD
    a = ((int(target + offset) + half - 1) // half) * half - offset
    ix = [i for i, t in enumerate(data["times"]) if a <= t < a + half and t >= target]
    if not ix:
        return []
    frame = []
    for n in range(len(data["frames"][0])):
        vals = [data["frames"][i][n]["gmax"] for i in ix]
        frame.append(max((v for v in vals if v is not None), default=None))
    return [(a, frame)]


def forecast(data, districts, now):
    """{window start: {region: [(gust, district), ...]}} for gusts of MIN and above."""
    grid = data["grid"]
    areas = []
    for f in districts["features"]:
        p = f.get("properties") or {}
        name = next((p[k] for k in KEYS if p.get(k)), None)
        if name:
            areas.append((p.get("region") or "O‘zbekiston", name, samples(polygons(f))))
    out = {}
    for start, frame in windows(data, now):
        regions = {}
        for region, name, pts in areas:
            values = (at(lat, lon, grid, frame) for lon, lat in pts)
            top = max((v for v in values if v is not None), default=0)
            if top >= MIN:
                regions.setdefault(region, []).append((top, name))
        if regions:
            out[start] = {r: sorted(d, reverse=True) for r, d in regions.items()}
    return out


def fresh(found, sent):
    """Windows worth posting: never posted, a new region, or a stronger colour band."""
    out = {}
    for start, regions in found.items():
        old = sent.get(str(start), {})
        if any(level(d[0][0]) > old.get(r, -1) for r, d in regions.items()):
            out[start] = regions
    return out


def title(start):
    d = datetime.fromtimestamp(start, TASHKENT)
    hours = "00:00 dan 12:00 gacha" if d.hour == 0 else "12:00 dan 00:00 gacha"
    return "%d-%s, soat %s" % (d.day, MONTHS[d.month - 1], hours)


def visible(text):
    """Caption length as Telegram counts it: without tags, in UTF-16 units."""
    return len(re.sub(r"<[^>]+>", "", text).encode("utf-16-le")) // 2


def caption(start, regions):
    """Affected regions and districts, shortened until Telegram's photo caption limit fits."""
    order = sorted(regions.items(), key=lambda x: -x[1][0][0])
    head, advice = ADVICE[level(order[0][1][0][0])]  # strongest region decides
    # None = every district, 0 = only the region and its maximum
    for limit in (None, TOP, 3, 1, 0):
        lines = []
        for region, districts in order:
            icon = BANDS[level(districts[0][0])][1]
            if limit == 0:
                lines.append("%s %s: %.0f m/s gacha" % (icon, region, districts[0][0]))
                continue
            shown = districts[:limit]
            items = ", ".join("%s %.0f" % (name, gust) for gust, name in shown)
            rest = len(districts) - len(shown)
            if rest:
                items += " va yana %d ta" % rest
            lines.append("%s <b>%s</b> (m/s): %s" % (icon, region, items))
        text = ("<b>%s</b>\n🗓 %s\n\n%s\n\n%s\n\n"
                "<i>ℹ️ Norasmiy ogohlantirish, model prognoziga asoslangan.</i>\n\n"
                "Meteokuzatuv | @kuzatuv_meteo"
                % (head, title(start), "\n".join(lines), advice))
        if visible(text) <= CAPTION_MAX:
            break
    return text


def pictures(starts):
    """{window start: PNG bytes}, made by the map page's own png() function."""
    from playwright.sync_api import sync_playwright

    server, url = None, BASE + "/index.html"
    if not BASE.startswith("http"):
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=BASE)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = "http://127.0.0.1:%d/index.html" % server.server_port
    out = {}
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 420, "height": 800})
            page.goto(url, timeout=90000)
            page.wait_for_function("wins && wins.length && districts", timeout=90000)
            page.evaluate("setMode('gust')")
            for start in starts:
                i = page.evaluate("t => wins.findIndex(w => w.t === t)", start)
                if i < 0:
                    raise RuntimeError("the map has no window for %s" % title(start))
                with page.expect_download(timeout=90000) as download:
                    page.evaluate("i => png(i)", i)
                with open(download.value.path(), "rb") as f:
                    out[start] = f.read()
            browser.close()
    finally:
        if server:
            server.shutdown()
    return out


def report(r):
    res = json.load(r)
    if res.get("ok"):
        m = res.get("result", {})
        note("Telegramga yuborildi: %s, xabar #%s" % (m.get("chat", {}).get("title", CHAT), m.get("message_id")))
    return bool(res.get("ok"))


def send_text(text):
    """Plain sendMessage with a JSON body, the same way as air_alert.py."""
    body = {"chat_id": CHAT, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if PANEL:
        body["reply_markup"] = {"inline_keyboard": [[{"text": "💨 Shamol xaritasi", "url": PANEL}]]}
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % TG,
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return report(r)
    except urllib.error.HTTPError as e:
        note("Telegram xatosi (matn): " + e.read().decode()[:300], "error")
    except Exception as e:
        note("Telegram xatosi (matn): %s" % e, "error")
    return False


def send(text, photo):
    fields = {"chat_id": CHAT, "caption": text, "parse_mode": "HTML"}
    if PANEL:
        fields["reply_markup"] = json.dumps(
            {"inline_keyboard": [[{"text": "💨 Shamol xaritasi", "url": PANEL}]]})
    mark = uuid.uuid4().hex
    body = b"".join(
        ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (mark, k, v)).encode()
        for k, v in fields.items())
    body += ('--%s\r\nContent-Disposition: form-data; name="photo"; filename="shamol.png"\r\n'
             "Content-Type: image/png\r\n\r\n" % mark).encode()
    body += photo + ("\r\n--%s--\r\n" % mark).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendPhoto" % TG, data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=" + mark})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return report(r)
    except urllib.error.HTTPError as e:
        note("Telegram xatosi (rasm): " + e.read().decode()[:300], "error")
    except Exception as e:
        note("Telegram xatosi (rasm): %s" % e, "error")
    return False


def main():
    state = {}
    if os.path.exists(STATE_IN):
        try:
            with open(STATE_IN) as f:
                state = json.load(f)
        except Exception:
            pass

    now = time.time()
    data = load("wind.json")
    if not data.get("times") or max(data["times"]) < now + 24 * 3600:
        print("wind.json is out of date", file=sys.stderr)
        return 1
    if len(data["frames"][0]) != data["grid"]["ny"] * data["grid"]["nx"]:
        print("wind.json does not match its grid", file=sys.stderr)
        return 1

    found = forecast(data, load("districts.json"), now)
    # forget windows that are over
    sent = {k: v for k, v in state.get("sent", {}).items() if int(k) + 12 * 3600 > now}
    # a run started by hand posts the current forecast even if it was posted before
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    news = found if manual else fresh(found, sent)
    if DRY_RUN:
        note("DRY_RUN yoqilgan: Telegramga hech narsa yuborilmaydi", "warning")
    code = 0
    if not news:
        note("Yuborilmadi: %s" % ("bu vaqt uchun avval yuborilgan" if found
                                 else "keyingi 12 soatlik oynada 15 m/s va undan kuchli shamol yo‘q"))
    else:
        try:
            images = pictures(sorted(news))
        except Exception as e:
            note("PNG tayyorlanmadi, faqat matn yuboriladi: %s" % str(e)[:300], "warning")
            images = {}
        for start in sorted(news):
            text = caption(start, news[start])
            photo = images.get(start)
            print(text, "\n[PNG: %d bytes]\n" % len(photo or b""))
            if DRY_RUN:
                if photo:
                    with open("preview_%d.png" % start, "wb") as f:
                        f.write(photo)
            elif (photo and send(text, photo)) or send_text(text):
                old = sent.setdefault(str(start), {})
                for r, d in news[start].items():
                    old[r] = max(old.get(r, -1), level(d[0][0]))
            else:
                code = 1

    with open(STATE_OUT, "w") as f:
        json.dump({"sent": sent}, f)
    return code


if __name__ == "__main__":
    sys.exit(main())
