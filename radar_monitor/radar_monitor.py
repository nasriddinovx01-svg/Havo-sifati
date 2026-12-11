#!/usr/bin/env python3
"""radar.meteo.uz: oxirgi 60 daqiqalik radar animatsiyasi + kuchli yog'in zonalari.

Brauzer ishlatilmaydi: sayt o'zi ishlatadigan ochiq API dan to'g'ridan-to'g'ri
foydalaniladi:
  GET /api/radars/{radar}/frames?product=DBZH_l_cappi&date=YYYY-MM-DD
  GET /api/tiles/{radar}/{product}/{YYYY-MM-DDTHH-MM-SS}/{z}/{x}/{y}.png
Telegramga bitta xabar ketadi: MP4 video + izohida kuchli yog'in zonalari.
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageDraw, ImageFont

SITE = "https://radar.meteo.uz"
PRODUCT = "DBZH_l_cappi"
RADARS = {"radar1": "Bekobod", "radar2": "Urganch", "radar3": "Buxoro", "radar4": "Namangan"}

UTC = timezone.utc
TZ = timezone(timedelta(hours=5))  # Toshkent
ROOT = Path(__file__).resolve().parent
OUT = Path(os.getenv("OUTPUT_DIR", str(ROOT / "output")))
CACHE = Path(os.getenv("CACHE_DIR", str(ROOT / "cache")))
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT = (os.getenv("CHAT") or os.getenv("CHAT_ID") or "@kuzatuv_meteo").strip()

RADAR_Z = int(os.getenv("RADAR_ZOOM", "6"))      # radar tile zoom (saytda shu zoom ishlaydi)
BASE_Z = int(os.getenv("BASEMAP_ZOOM", "7"))     # asos xarita zoomi
WINDOW_MIN = int(os.getenv("WINDOW_MINUTES", "60"))
STEP_MIN = 5
STRONG_DBZ = float(os.getenv("STRONG_DBZ", "40"))  # "kuchli yog'in" chegarasi
MIN_PIXELS = int(os.getenv("MIN_PIXELS", "3"))     # shovqinni kesish
VIDEO_WIDTH = int(os.getenv("VIDEO_WIDTH", "1280"))
BBOX = (55.5, 36.5, 74.0, 46.0)  # lon_min, lat_min, lon_max, lat_max (O'zbekiston + atrof)

HEADERS = {"User-Agent": "radar-monitor/2.0 (GitHub Actions; O'zbekiston ob-havo kanali)"}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

# radar.meteo.uz legendasi (skrinshotdan olingan ranglar -> dBZ)
LEGEND = [
    (5, (4, 233, 231)), (10, (1, 159, 244)), (15, (3, 0, 244)), (20, (2, 253, 2)),
    (25, (1, 197, 1)), (30, (0, 142, 0)), (35, (253, 248, 2)), (40, (229, 188, 0)),
    (45, (253, 149, 0)), (50, (253, 0, 0)), (55, (212, 0, 0)), (60, (188, 0, 0)),
    (65, (248, 0, 253)), (70, (152, 84, 198)),
]
LEG_DBZ = np.array([d for d, _ in LEGEND], dtype=np.float32)
LEG_RGB = np.array([c for _, c in LEGEND], dtype=np.float32)

REGION_KEYS = (
    "viloyat", "viloyat_nomi", "region", "region_name", "oblast", "province", "state",
    "adm1_name", "adm1", "admin1", "shapegroup", "parent", "parent_name", "area",
)


def log(msg: str) -> None:
    print(msg, flush=True)


# ----------------------------------------------------------------- geometriya
def lonlat_to_px(lon: float, lat: float, z: int, ts: int = 256) -> tuple[float, float]:
    n = (2 ** z) * ts
    lat = max(min(lat, 85.0511), -85.0511)
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.log(math.tan(math.radians(lat)) + 1.0 / math.cos(math.radians(lat))) / math.pi) / 2.0 * n
    return x, y


def tile_px_to_lonlat(z: int, x: int, y: int, px: np.ndarray, py: np.ndarray, size: int):
    n = 2 ** z
    u = (x + (px + 0.5) / size) / n
    v = (y + (py + 0.5) / size) / n
    lon = u * 360.0 - 180.0
    lat = np.degrees(np.arctan(np.sinh(np.pi * (1.0 - 2.0 * v))))
    return lon, lat


def points_in_ring(lon: np.ndarray, lat: np.ndarray, ring: list) -> np.ndarray:
    """Vektorlashtirilgan ray-casting."""
    inside = np.zeros(lon.shape, dtype=bool)
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
        if y1 == y2:
            continue
        cond = (y1 > lat) != (y2 > lat)
        xint = (x2 - x1) * (lat - y1) / (y2 - y1) + x1
        inside ^= cond & (lon < xint)
    return inside


def load_districts() -> list[dict]:
    path = ROOT / "districts.json"
    if not path.exists():
        raise RuntimeError("radar_monitor/districts.json topilmadi")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
        raise RuntimeError("districts.json GeoJSON FeatureCollection formatida emas")

    feats = []
    for f in data["features"]:
        props = f.get("properties") or {}
        geom = f.get("geometry") or {}
        gtype, coords = geom.get("type"), geom.get("coordinates")
        if gtype == "Polygon":
            polys = [coords]
        elif gtype == "MultiPolygon":
            polys = coords
        else:
            continue
        xs = [p[0] for poly in polys for p in poly[0]]
        ys = [p[1] for poly in polys for p in poly[0]]
        if not xs:
            continue
        if max(map(abs, xs)) > 180 or max(map(abs, ys)) > 90:
            raise RuntimeError("districts.json koordinatalari lon/lat (EPSG:4326) emas")
        feats.append({
            "name": str(props.get("name") or "").strip(),
            "props": props,
            "polys": polys,
            "bounds": (min(xs), min(ys), max(xs), max(ys)),
        })

    # viloyat nomi qaysi maydonda ekanini aniqlash
    key = None
    lower = {}
    for f in feats:
        for k in f["props"]:
            lower.setdefault(k.lower(), k)
    for cand in REGION_KEYS:
        real = lower.get(cand)
        if real and any(isinstance(f["props"].get(real), str) and f["props"].get(real).strip() for f in feats):
            key = real
            break
    for f in feats:
        f["region"] = str(f["props"].get(key) or "").strip() if key else ""
    log(f"GeoJSON: {len(feats)} tuman, viloyat maydoni: {key or 'topilmadi'}")
    if feats:
        log(f"GeoJSON maydonlari: {sorted(feats[0]['props'].keys())}")
    return feats


# ------------------------------------------------------------------------ HTTP
def http_get(url: str, params: dict | None = None, retries: int = 2, timeout: int = 25):
    last = None
    for attempt in range(retries + 1):
        try:
            r = SESSION.get(url, params=params, timeout=timeout)
            if r.status_code in (204, 404):
                return None
            if r.status_code >= 500:
                raise RuntimeError(f"HTTP {r.status_code}")
            r.raise_for_status()
            return r
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1 + attempt)
    raise RuntimeError(f"{url}: {last}")


# ----------------------------------------------------------------- radar kadrlari
TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})T(\d{2})[-:](\d{2})[-:](\d{2})")


def parse_frames(text: str) -> list[str]:
    found = {f"{d}T{h}-{m}-{s}" for d, h, m, s in TS_RE.findall(text)}
    if found:
        return sorted(found)
    # zaxira: epoch sekund/millisekund
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return []
    stamps = set()

    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
        elif isinstance(o, (int, float)) and not isinstance(o, bool):
            v = float(o)
            if 1.2e12 < v < 3e12:
                v /= 1000.0
            if 1.2e9 < v < 3e9:
                stamps.add(datetime.fromtimestamp(v, UTC).strftime("%Y-%m-%dT%H-%M-%S"))

    walk(data)
    return sorted(stamps)


def stamp_dt(stamp: str) -> datetime:
    return datetime.strptime(stamp, "%Y-%m-%dT%H-%M-%S").replace(tzinfo=UTC)


def get_frames(rid: str, now: datetime) -> list[tuple[datetime, str]]:
    dates = [now.strftime("%Y-%m-%d")]
    prev = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if now.hour < 2:
        dates.append(prev)
    stamps: set[str] = set()
    for date in dates:
        r = http_get(f"{SITE}/api/radars/{rid}/frames", params={"product": PRODUCT, "date": date})
        if r is None:
            continue
        (OUT / f"frames_{rid}_{date}.txt").write_text(r.text[:4000], encoding="utf-8")
        stamps.update(parse_frames(r.text))
    frames = sorted((stamp_dt(s), s) for s in stamps)
    log(f"{rid} ({RADARS[rid]}): {len(frames)} ta kadr" + (f", oxirgi {frames[-1][1]}" if frames else ""))
    return frames


def pick_slots(frames_by_radar: dict) -> list[datetime]:
    latest = max((f[-1][0] for f in frames_by_radar.values() if f), default=None)
    if latest is None:
        return []
    end = latest.replace(second=0, microsecond=0)
    end -= timedelta(minutes=end.minute % STEP_MIN)
    n = WINDOW_MIN // STEP_MIN
    return [end - timedelta(minutes=STEP_MIN * i) for i in range(n, -1, -1)]


def nearest_frame(frames: list, slot: datetime, tol_s: int = 150):
    best = None
    for dt, stamp in frames:
        d = abs((dt - slot).total_seconds())
        if d <= tol_s and (best is None or d < best[0]):
            best = (d, stamp)
    return best[1] if best else None


def radar_tile_range() -> tuple[range, range]:
    x0, y0 = lonlat_to_px(BBOX[0], BBOX[3], RADAR_Z)
    x1, y1 = lonlat_to_px(BBOX[2], BBOX[1], RADAR_Z)
    return range(int(x0 // 256), int(x1 // 256) + 1), range(int(y0 // 256), int(y1 // 256) + 1)


def fetch_radar_tile(args):
    rid, stamp, x, y = args
    url = f"{SITE}/api/tiles/{rid}/{PRODUCT}/{stamp}/{RADAR_Z}/{x}/{y}.png"
    try:
        r = http_get(url, retries=1, timeout=20)
        if r is None:
            return args, None
        return args, Image.open(BytesIO(r.content)).convert("RGBA")
    except Exception:  # noqa: BLE001
        return args, None


# ------------------------------------------------------------- soxta nuqtalar
# radar joylari taxminiy (lon, lat); aniq koordinata bo'lsa shu yerga yozing
RADAR_POS = {"radar1": (69.27, 40.22), "radar2": (60.63, 41.55), "radar3": (64.42, 39.77), "radar4": (71.67, 41.00)}
CLUTTER_KM = float(os.getenv("CLUTTER_KM", "35"))
SPECKLE = int(os.getenv("SPECKLE_PIXELS", "6"))


def static_pixels(frames: list) -> set:
    """Soat davomida kadrlarning 75 foizida bir joyda turgan piksellar."""
    if len(frames) < 6:
        return set()
    count: dict = {}
    for tiles in frames:
        for k, im in tiles.items():
            if im is not None:
                count[k] = count.get(k, 0) + (np.asarray(im)[..., 3] > 0).astype(np.int16)
    out = set()
    for (tx, ty), c in count.items():
        ys, xs = np.nonzero(c >= 0.75 * len(frames))
        out.update(zip((xs + tx * 256).tolist(), (ys + ty * 256).tolist()))
    return out


def remove_clutter(rid: str, tiles: dict, static: set = frozenset()) -> None:
    """Mayda nuqtalar va radar markazi atrofidan chiqmaydigan dog'larni o'chiradi."""
    arrays = {k: np.array(im) for k, im in tiles.items() if im is not None}
    echo = set()
    for (tx, ty), a in arrays.items():
        ys, xs = np.nonzero(a[..., 3] > 0)
        echo.update(zip((xs + tx * 256).tolist(), (ys + ty * 256).tolist()))
    lon, lat = RADAR_POS[rid]
    cx, cy = lonlat_to_px(lon, lat, RADAR_Z)
    km_px = 156.543 * math.cos(math.radians(lat)) / 2 ** RADAR_Z
    r2 = (CLUTTER_KM / km_px) ** 2
    while echo:
        stack = [echo.pop()]
        comp = []
        while stack:
            x, y = stack.pop()
            comp.append((x, y))
            for n in ((x + dx, y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
                if n in echo:
                    echo.remove(n)
                    stack.append(n)
        near = sum((x - cx) ** 2 + (y - cy) ** 2 <= r2 for x, y in comp)
        fixed = len(comp) <= 150 and sum(p in static for p in comp) >= 0.6 * len(comp)
        if len(comp) < SPECKLE or near >= 0.8 * len(comp) or fixed:
            for x, y in comp:
                arrays[(x // 256, y // 256)][y % 256, x % 256, 3] = 0
    for k, a in arrays.items():
        tiles[k] = Image.fromarray(a, "RGBA")


# --------------------------------------------------------------------- asos xarita
def canvas_geometry():
    px0, py0 = lonlat_to_px(BBOX[0], BBOX[3], BASE_Z)
    px1, py1 = lonlat_to_px(BBOX[2], BBOX[1], BASE_Z)
    ox, oy = int(px0), int(py0)
    return ox, oy, int(px1) - ox + 1, int(py1) - oy + 1


def fetch_osm_tile(args):
    x, y = args
    try:
        r = http_get(f"https://tile.openstreetmap.org/{BASE_Z}/{x}/{y}.png", retries=1)
        if r is None:
            return args, None
        return args, Image.open(BytesIO(r.content)).convert("RGB")
    except Exception:  # noqa: BLE001
        return args, None


def build_basemap(districts: list[dict]) -> Image.Image:
    ox, oy, w, h = canvas_geometry()
    cache_file = CACHE / f"basemap_z{BASE_Z}.png"
    if cache_file.exists():
        try:
            img = Image.open(cache_file).convert("RGB")
            if img.size == (w, h):
                log("Asos xarita keshdan olindi")
                return add_boundaries(img, districts)
        except Exception:  # noqa: BLE001
            pass

    base = Image.new("RGB", (w, h), (226, 229, 232))
    xs = range(ox // 256, (ox + w) // 256 + 1)
    ys = range(oy // 256, (oy + h) // 256 + 1)
    jobs = [(x, y) for x in xs for y in ys]
    got = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for (x, y), tile in pool.map(fetch_osm_tile, jobs):
            if tile is not None:
                base.paste(tile, (x * 256 - ox, y * 256 - oy))
                got += 1
    log(f"Asos xarita: {got}/{len(jobs)} tile")
    if got >= len(jobs) * 0.8:
        CACHE.mkdir(parents=True, exist_ok=True)
        base.save(cache_file)
    return add_boundaries(base, districts)


def add_boundaries(img: Image.Image, districts: list[dict]) -> Image.Image:
    """Tuman chegaralari: ingichka, och, nomsiz (nomlar asos xaritada bor)."""
    ox, oy, _, _ = canvas_geometry()
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for f in districts:
        for poly in f["polys"]:
            for ring in poly:
                pts = []
                for lon, lat, *_ in ring:
                    x, y = lonlat_to_px(lon, lat, BASE_Z)
                    pts.append((x - ox, y - oy))
                if len(pts) > 1:
                    d.line(pts, fill=(70, 70, 70, 70), width=1)
    return Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")


# ---------------------------------------------------------------------- chizish
def font(size: int, bold: bool = False):
    names = ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"]
    for n in names:
        for base in ("", "/usr/share/fonts/truetype/dejavu/"):
            try:
                return ImageFont.truetype(base + n, size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


def radar_layer(tiles: dict) -> Image.Image:
    """Bitta radar tile'larini asos xarita koordinatalariga joylab, alpha qatlam qaytaradi."""
    ox, oy, w, h = canvas_geometry()
    layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    scale = 2 ** (BASE_Z - RADAR_Z)
    size = 256 * scale
    for (x, y), img in tiles.items():
        if img is None:
            continue
        tile = img.resize((size, size), Image.NEAREST) if img.size != (size, size) else img
        layer.paste(tile, (x * size - ox, y * size - oy))
    return layer


def draw_frame(base: Image.Image, layers: list[Image.Image], slot: datetime) -> Image.Image:
    img = base.convert("RGBA")
    for layer in layers:
        img = Image.alpha_composite(img, layer)
    d = ImageDraw.Draw(img)
    w, h = img.size

    local = slot.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    title = f"Radar · {local} (Toshkent)  ·  {slot.strftime('%H:%M')} UTC"
    f1 = font(22, True)
    tw = d.textlength(title, font=f1)
    d.rounded_rectangle((12, 12, 12 + tw + 24, 12 + 40), radius=8, fill=(255, 255, 255, 225))
    d.text((24, 20), title, font=f1, fill=(20, 24, 30, 255))

    # legenda
    lx, ly, cw, ch = 14, h - 70, 30, 16
    d.rounded_rectangle((lx - 8, ly - 26, lx + cw * len(LEGEND) + 8, ly + ch + 24), radius=8, fill=(255, 255, 255, 225))
    f2 = font(13)
    d.text((lx, ly - 22), "Reflektivlik (dBZ)", font=f2, fill=(20, 24, 30, 255))
    for i, (dbz, rgb) in enumerate(LEGEND):
        d.rectangle((lx + i * cw, ly, lx + (i + 1) * cw - 1, ly + ch), fill=rgb + (255,))
        if dbz % 10 == 0 or dbz == 5:
            d.text((lx + i * cw, ly + ch + 3), f"{dbz}" + ("+" if dbz == 70 else ""), font=f2, fill=(20, 24, 30, 255))

    f3 = font(12)
    note = "© OpenStreetMap contributors · radar.meteo.uz"
    nw = d.textlength(note, font=f3)
    d.rectangle((w - nw - 14, h - 22, w, h), fill=(255, 255, 255, 200))
    d.text((w - nw - 7, h - 19), note, font=f3, fill=(40, 40, 40, 255))
    return img.convert("RGB")


# ----------------------------------------------------------------------- tahlil
def tile_dbz(img: Image.Image):
    """RGBA tile -> (dbz massivi (nan = yo'q))."""
    a = np.asarray(img, dtype=np.float32)
    rgb, alpha = a[..., :3], a[..., 3]
    dist = np.sqrt(((rgb[:, :, None, :] - LEG_RGB[None, None, :, :]) ** 2).sum(-1))
    idx = dist.argmin(-1)
    ok = (alpha >= 200) & (dist.min(-1) <= 70)
    dbz = np.where(ok, LEG_DBZ[idx], np.nan)
    return dbz


def strong_zones(tiles_by_radar: dict, districts: list[dict], threshold: float = STRONG_DBZ) -> dict:
    """{district_index: {'pixels', 'max', 'box'}} threshold va undan kuchli belgilar uchun."""
    pts_lon, pts_lat, pts_dbz = [], [], []
    for tiles in tiles_by_radar.values():
        for (x, y), img in tiles.items():
            if img is None:
                continue
            dbz = tile_dbz(img)
            mask = dbz >= threshold
            if not mask.any():
                continue
            py, px = np.nonzero(mask)
            lon, lat = tile_px_to_lonlat(RADAR_Z, x, y, px, py, img.width)
            pts_lon.append(lon)
            pts_lat.append(lat)
            pts_dbz.append(dbz[py, px])
    if not pts_lon:
        return {}
    lon = np.concatenate(pts_lon)
    lat = np.concatenate(pts_lat)
    dbz = np.concatenate(pts_dbz)

    result = {}
    for i, f in enumerate(districts):
        x0, y0, x1, y1 = f["bounds"]
        m = (lon >= x0) & (lon <= x1) & (lat >= y0) & (lat <= y1)
        if not m.any():
            continue
        plon, plat, pd = lon[m], lat[m], dbz[m]
        inside = np.zeros(plon.shape, dtype=bool)
        for poly in f["polys"]:
            cur = points_in_ring(plon, plat, poly[0])
            for hole in poly[1:]:
                cur &= ~points_in_ring(plon, plat, hole)
            inside |= cur
        n = int(inside.sum())
        if n >= MIN_PIXELS:
            elon, elat = plon[inside], plat[inside]
            box = [float(elon.min()), float(elat.min()), float(elon.max()), float(elat.max())]
            result[i] = {"pixels": n, "max": float(pd[inside].max()), "box": box,
                         "score": float(np.clip(pd[inside] - 10, 1, None).sum())}
    return result


def region_lines(zones: dict, districts: list[dict]) -> str:
    groups: dict[str, list] = {}
    for i, z in zones.items():
        groups.setdefault(districts[i]["region"], []).append((z["score"], districts[i]["name"]))
    lines = []
    for region in sorted(groups, key=lambda r: -sum(n for n, _ in groups[r])):
        names = ", ".join(n for _, n in sorted(groups[region], reverse=True) if n)
        label = region_label(region)
        lines.append(f"📍 {label}: {names}")
    return "\n".join(lines)


def is_main(z: dict) -> bool:
    """Asosiy namli bulut: yetarlicha katta va juda kuchsiz emas."""
    return z["pixels"] >= 15 and z["max"] >= 20


def zones_message(rain: dict, strong: dict, districts: list[dict], slot: datetime, stale_min: int) -> str:
    local = slot.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    text = (
        f"🛰 Radar ma'lumoti\n🕒 {local} (Toshkent vaqti)\n\n"
        "🌧 Radarda namga to'yingan bulutlar qayd etildi. "
        "Quyidagi hududlarda yog'ingarchilik kuzatilayotgan bo'lishi mumkin:\n"
    )
    text += region_lines(rain, districts)
    if strong:
        text += ("\n\n🌦 Ayrim joylarda yog'in biroz kuchliroq bo'lishi mumkin "
                 "(qisqa muddatli, mahalliy):\n" + region_lines(strong, districts))
    if stale_min > 20:
        text += f"\n\n⚠️ Radar ma'lumoti {stale_min} daqiqa oldin yangilangan."
    return text + "\n\nOʻzgidromet | radar.meteo.uz\n@kuzatuv_meteo"



# ------------------------------------------------------------ harakat bahosi
GRID = 0.05  # daraja; ~5 km
NX = int(round((BBOX[2] - BBOX[0]) / GRID))
NY = int(round((BBOX[3] - BBOX[1]) / GRID))
UZ_CENTER = (64.5, 41.5)
DIRS = ["shimol", "shimoli-sharq", "sharq", "janubi-sharq", "janub", "janubi-g'arb", "g'arb", "shimoli-g'arb"]
LOC = {"shimol": "shimolida", "shimoli-sharq": "shimoli-sharqida", "sharq": "sharqida",
       "janubi-sharq": "janubi-sharqida", "janub": "janubida", "janubi-g'arb": "janubi-g'arbida",
       "g'arb": "g'arbida", "shimoli-g'arb": "shimoli-g'arbida"}


def compass(east: float, north: float) -> str:
    bearing = (math.degrees(math.atan2(east, north)) + 360) % 360
    return DIRS[int(((bearing + 22.5) % 360) // 45)]


def district_grid(districts: list[dict]) -> np.ndarray:
    """Har bir katak qaysi tumanga tegishli (-1 = O'zbekiston tashqarisi)."""
    g = np.full((NY, NX), -1, dtype=np.int32)
    for i, f in enumerate(districts):
        x0, y0, x1, y1 = f["bounds"]
        ix0, ix1 = max(0, int((x0 - BBOX[0]) / GRID)), min(NX, int((x1 - BBOX[0]) / GRID) + 1)
        iy0, iy1 = max(0, int((y0 - BBOX[1]) / GRID)), min(NY, int((y1 - BBOX[1]) / GRID) + 1)
        if ix0 >= ix1 or iy0 >= iy1:
            continue
        yy, xx = np.mgrid[iy0:iy1, ix0:ix1]
        lon = BBOX[0] + (xx.ravel() + 0.5) * GRID
        lat = BBOX[1] + (yy.ravel() + 0.5) * GRID
        inside = np.zeros(lon.shape, dtype=bool)
        for poly in f["polys"]:
            cur = points_in_ring(lon, lat, poly[0])
            for hole in poly[1:]:
                cur &= ~points_in_ring(lon, lat, hole)
            inside |= cur
        sub = g[iy0:iy1, ix0:ix1].ravel()
        sub[inside & (sub < 0)] = i
        g[iy0:iy1, ix0:ix1] = sub.reshape(iy1 - iy0, ix1 - ix0)
    return g


def rain_grid(tiles_by_radar: dict, thr: float = 20.0) -> np.ndarray:
    g = np.zeros((NY, NX), dtype=bool)
    for tiles in tiles_by_radar.values():
        for (x, y), img in tiles.items():
            if img is None:
                continue
            mask = tile_dbz(img) >= thr
            if not mask.any():
                continue
            py, px = np.nonzero(mask)
            lon, lat = tile_px_to_lonlat(RADAR_Z, x, y, px, py, img.width)
            ix = ((lon - BBOX[0]) / GRID).astype(int)
            iy = ((lat - BBOX[1]) / GRID).astype(int)
            ok = (ix >= 0) & (ix < NX) & (iy >= 0) & (iy < NY)
            g[iy[ok], ix[ok]] = True
    return g


def best_shift(a: np.ndarray, b: np.ndarray, maxs: int = 10):
    """a ni qanchaga siljitsak b ga eng ko'p mos tushadi: (dx, dy, mos_ulush)."""
    cands = sorted(((dx, dy) for dx in range(-maxs, maxs + 1) for dy in range(-maxs, maxs + 1)),
                   key=lambda t: math.hypot(*t))
    best, best_score = (0, 0), -1
    for dx, dy in cands:
        score = int((np.roll(np.roll(a, dy, 0), dx, 1) & b).sum())
        if score > best_score:
            best, best_score = (dx, dy), score
    return best[0], best[1], best_score / max(1, int(a.sum()))


def region_label(region: str) -> str:
    """Hudud nomiga turini qo'shadi: viloyat / shahri; Qoraqalpog'iston doim "Res." deb yoziladi."""
    if not region:
        return "Tumanlar"
    low = region.lower()
    for ch in ("ʻ", "ʼ", "'", "’", "`", "‘"):
        low = low.replace(ch, "")
    # Qoraqalpog'iston viloyat emas: "Qoraqalpog'iston Res." (lotin, kirill va ruscha yozuvlar)
    if low.startswith(("qoraqalpog", "karakalpak", "каракалпак", "қорақалпоғ", "қорақалпок", "қорақалпоқ")):
        name = re.sub(r"\s*(avtonom|respublikasi|respublika|res\.?|автоном\w*|республика\w*)\b\.?", "", region, flags=re.I).strip()
        return f"{name} Res."
    if low.endswith(("viloyati", "respublikasi", "shahri")):
        return region
    m = re.match(r"^(.*?)\s+(v|vil|viloyat)\.?$", region, flags=re.I)
    if m:
        return m.group(1) + " viloyati"
    return region + " viloyati"


def motion_text(prev: np.ndarray, last: np.ndarray, dt_min: float, dgrid: np.ndarray, districts: list[dict]) -> str:
    if dt_min < 10:
        return ""
    inside = dgrid >= 0
    lines = []
    for title, gm, is_in in (("O'zbekiston hududidagi zonalar", inside, True),
                             ("Chegaradan tashqaridagi zonalar", ~inside, False)):
        a, b = prev & gm, last & gm
        if int(a.sum()) < 15 or int(b.sum()) < 15:
            continue
        dx, dy, frac = best_shift(a, last)
        if frac < 0.25:
            lines.append(f"• {title}: harakat yo'nalishini aniq baholab bo'lmadi.")
            continue
        km_e = dx * GRID * 111.0 * math.cos(math.radians(UZ_CENTER[1]))
        km_n = dy * GRID * 111.0
        speed = math.hypot(km_e, km_n) / (dt_min / 60.0)
        iy, ix = np.nonzero(b)
        clon = BBOX[0] + (ix.mean() + 0.5) * GRID
        clat = BBOX[1] + (iy.mean() + 0.5) * GRID
        where = ""
        if not is_in:
            d = compass((clon - UZ_CENTER[0]) * math.cos(math.radians(UZ_CENTER[1])), clat - UZ_CENTER[1])
            where = f" (O'zbekistonning {LOC[d]})"
        if speed < 8:
            lines.append(f"• {title}{where}: deyarli joyida turibdi.")
            continue
        d = compass(km_e, km_n)
        d = compass(km_e, km_n)
        txt = f"• {title}{where}: {d} tomon yo'nalgan."
        k = 60.0 / dt_min
        fy, fx = iy + int(round(dy * k)), ix + int(round(dx * k))
        ok = (fx >= 0) & (fx < NX) & (fy >= 0) & (fy < NY)
        hit = dgrid[fy[ok], fx[ok]]
        hit = hit[hit >= 0]
        regs: dict[str, int] = {}
        for i in hit:
            regs[districts[i]["region"]] = regs.get(districts[i]["region"], 0) + 1
        top = [r for r, n in sorted(regs.items(), key=lambda t: -t[1]) if n >= 3][:3]
        if top:
            txt += " Keyingi soatda " + ", ".join(region_label(r) for r in top) + " tomon siljishi kutilmoqda."
        elif not is_in:
            txt += " O'zbekistonga kirishi kutilmayapti."
        lines.append(txt)
    if not lines:
        return ""
    return (f"\n\n🧭 Harakat yo'nalishi (taxminiy):\n" + "\n".join(lines))


# ------------------------------------------------------------- yaqinlashtirish
def sharp_base(box: tuple) -> Image.Image:
    """Tanlangan joyning yuqori zoomli OSM xaritasi (bir marta olinadi)."""
    ox, oy, w, h = canvas_geometry()
    left, upper, right, lower = box
    dz = max(0, min(3, math.ceil(math.log2(w / (right - left)))))
    k, z = 2 ** dz, BASE_Z + dz
    x0, y0 = int((ox + left) * k), int((oy + upper) * k)
    cw, ch = int((right - left) * k), int((lower - upper) * k)
    base = Image.new("RGB", (cw, ch), (226, 229, 232))
    for tx in range(x0 // 256, (x0 + cw) // 256 + 1):
        for ty in range(y0 // 256, (y0 + ch) // 256 + 1):
            try:
                r = http_get(f"https://tile.openstreetmap.org/{z}/{tx}/{ty}.png", retries=1)
                if r is not None:
                    base.paste(Image.open(BytesIO(r.content)).convert("RGB"), (tx * 256 - x0, ty * 256 - y0))
            except Exception as exc:  # noqa: BLE001
                log(f"Xarita bo'lagi olinmadi: {exc}")
    return base.resize((w, h), Image.LANCZOS).convert("RGBA")


def sharp_compose(basemap: Image.Image, box: tuple, layers: list, ids: list, strong: dict, districts: list[dict]) -> Image.Image:
    """Tayyor xarita ustiga bitta vaqtdagi radar qatlamlari va chegaralarni chizadi."""
    ox, oy, w, h = canvas_geometry()
    left, upper, right, lower = box
    img = basemap.copy()
    for layer in layers:
        img = Image.alpha_composite(img, layer.resize((w, h), Image.NEAREST, box=box))
    d = ImageDraw.Draw(img)
    sx = w / (right - left)
    for i in ids:
        color = (150, 0, 150, 255) if i in strong else (40, 90, 200, 255)
        for poly in districts[i]["polys"]:
            pts = [lonlat_to_px(p[0], p[1], BASE_Z) for p in poly[0]]
            d.line([((x - ox - left) * sx, (y - oy - upper) * sx) for x, y in pts], fill=color, width=3)
    return img.convert("RGB")


def sharp_view(box: tuple, layers: list, ids: list, strong: dict, districts: list[dict]) -> Image.Image:
    return sharp_compose(sharp_base(box), box, layers, ids, strong, districts)


FPS = 10          # video kadr tezligi (silliq yaqinlashish uchun)
MAIN_HOLD = 5     # asosiy animatsiya kadri: 5 / 10 = 0.5 soniya
ZOOM_STEPS = int(os.getenv("ZOOM_STEPS", "14"))  # yaqinlashish/uzoqlashish kadrlari soni
ZOOM_HOLD_S = float(os.getenv("ZOOM_HOLD_SECONDS", "3"))
ZOOM_FIRST = os.getenv("ZOOM_FIRST", "0") == "1"


def _ease(t: float) -> float:
    """Silliq boshlanib, silliq to'xtaydigan harakat (ease-in-out)."""
    return t * t * (3 - 2 * t)


def _lerp_box(target: tuple, t: float, w: int, h: int) -> tuple:
    # masshtab (kenglik) logarifmik interpolyatsiya qilinadi: zoom bir tekisda ko'rinadi
    tw, th = target[2] - target[0], target[3] - target[1]
    cw = w * (tw / w) ** t
    ch = h * (th / h) ** t
    # markaz esa to'g'ri chiziq bo'ylab siljiydi
    cx = w / 2 + ((target[0] + target[2]) / 2 - w / 2) * t
    cy = h / 2 + ((target[1] + target[3]) / 2 - h / 2) * t
    left = min(max(cx - cw / 2, 0), w - cw)
    upper = min(max(cy - ch / 2, 0), h - ch)
    return (left, upper, left + cw, upper + ch)


def zoom_frames(base: Image.Image, slot_layers: list, zones: dict, strong: dict, districts: list[dict], times: list | None = None) -> list:
    """Yog'in belgisi bor (ko'pi bilan 4 ta) viloyatga silliq yaqinlashadi, o'sha yerda
    60 daqiqalik radar animatsiyasini ijro etadi, oxirgi kadrda to'xtaydi va uzoqlashadi.

    slot_layers: har bir vaqt uchun radar qatlamlari ro'yxati (eskisidan yangisiga).
    Qaytaradi: [(kadr, necha_marta_takrorlanadi), ...]
    """
    if not zones or not slot_layers:
        return []
    ox, oy, w, h = canvas_geometry()
    times = times or [""] * len(slot_layers)

    def composite(layers: list) -> Image.Image:
        img = base.convert("RGBA")
        for layer in layers:
            img = Image.alpha_composite(img, layer)
        return img

    full_first, full_last = composite(slot_layers[0]), composite(slot_layers[-1])

    def px(lon, lat):
        x, y = lonlat_to_px(lon, lat, BASE_Z)
        return x - ox, y - oy

    zones = {i: z for i, z in zones.items() if is_main(z)} or zones
    groups: dict[str, list[int]] = {}
    for i in zones:
        groups.setdefault(districts[i]["region"] or districts[i]["name"], []).append(i)
    top = sorted(groups.items(), key=lambda g: (sum(zones[i].get("score", zones[i]["pixels"]) for i in g[1])), reverse=True)[:4]

    out: list = []
    for region, ids in top:
        def outlined(full: Image.Image) -> Image.Image:
            m = full.copy()
            d = ImageDraw.Draw(m)
            for i in ids:
                for poly in districts[i]["polys"]:
                    color = (150, 0, 150, 255) if i in strong else (40, 90, 200, 255)
                    d.line([px(p[0], p[1]) for p in poly[0]], fill=color, width=2)
            return m

        marked_first, marked_last = outlined(full_first), outlined(full_last)
        x0, y0 = px(min(zones[i]["box"][0] for i in ids), max(zones[i]["box"][3] for i in ids))
        x1, y1 = px(max(zones[i]["box"][2] for i in ids), min(zones[i]["box"][1] for i in ids))
        cw = min(w, max((x1 - x0) * 1.3, (y1 - y0) * 1.3 * w / h, 320))
        ch = cw * h / w
        left = min(max((x0 + x1) / 2 - cw / 2, 0), w - cw)
        upper = min(max((y0 + y1) / 2 - ch / 2, 0), h - ch)
        target = (left, upper, left + cw, upper + ch)

        names = ", ".join(districts[i]["name"] for i in sorted(ids, key=lambda i: -zones[i].get("score", 0))[:4])
        title = ("Kuchli yog'in" if any(i in strong for i in ids) else "Yog'in") + f" bo'lishi mumkin: {region_label(region)}"

        def label(img: Image.Image, when: str) -> Image.Image:
            td = ImageDraw.Draw(img)
            td.rectangle((0, 0, w, 66), fill=(255, 255, 255))
            td.text((14, 8), title, font=font(24, True), fill=(180, 0, 0))
            td.text((14, 40), names, font=font(17), fill=(20, 24, 30))
            if when:
                f = font(24, True)
                tw = td.textlength(when, font=f)
                td.text((w - tw - 14, 8), when, font=f, fill=(20, 24, 30))
            return img

        # 1) yaqinlashish (animatsiyaning birinchi vaqtidagi kadr ustida)
        steps = []
        for n in range(1, ZOOM_STEPS + 1):
            box = _lerp_box(target, _ease(n / ZOOM_STEPS), w, h)
            steps.append(marked_first.resize((w, h), Image.BICUBIC, box=box).convert("RGB"))
        out += [(im, 1) for im in steps]

        # 2) yaqinlashtirilgan (yuqori aniqlikdagi) ko'rinishda butun animatsiya ijro etiladi
        try:
            basemap = sharp_base(target)
        except Exception as exc:  # noqa: BLE001
            log(f"sharp_base xatosi ({region}): {exc}")
            basemap = base.convert("RGBA").resize((w, h), Image.BICUBIC, box=target)
        zoomed = []
        for layers, when in zip(slot_layers, times):
            zoomed.append(label(sharp_compose(basemap, target, layers, ids, strong, districts), when))
        for a_ in (0.33, 0.66):
            out.append((Image.blend(steps[-1], zoomed[0], a_), 1))
        for im in zoomed[:-1]:
            out.append((im, MAIN_HOLD))
        out.append((zoomed[-1], max(MAIN_HOLD, int(ZOOM_HOLD_S * FPS))))

        # 3) uzoqlashish (oxirgi vaqtdagi kadr ustida)
        for n in range(1, ZOOM_STEPS + 1):
            box = _lerp_box(target, _ease(1 - n / ZOOM_STEPS), w, h)
            out.append((marked_last.resize((w, h), Image.BICUBIC, box=box).convert("RGB"), 1))
        out.append((full_last.convert("RGB"), 3))
    return out


# ------------------------------------------------------------------------ video
def make_video(frames: list[Image.Image], out_mp4: Path, tail: list | None = None) -> Path:
    tmp = OUT / "frames"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    ratio = VIDEO_WIDTH / frames[0].width
    size = (VIDEO_WIDTH - VIDEO_WIDTH % 2, int(frames[0].height * ratio) // 2 * 2)
    # (kadr, takror) juftliklari: asosiy kadrlar 0.5 s, yaqinlashish kadrlari 0.1 s
    main = [(fr, MAIN_HOLD) for fr in frames] + [(frames[-1], MAIN_HOLD * 3)]
    # Yaqinlashtirilgan animatsiya odatda oxirida (ZOOM_FIRST=1 bo'lsa, boshida)
    seq = list(tail or []) + main if ZOOM_FIRST else main + list(tail or [])
    n = 0
    for fr, count in seq:
        first = tmp / f"f_{n:04d}.png"
        fr.resize(size, Image.LANCZOS).save(first)
        n += 1
        for _ in range(count - 1):
            shutil.copyfile(first, tmp / f"f_{n:04d}.png")
            n += 1
    # Ovoz treki bo'lmasa Telegram MP4 ni GIF qilib ko'rsatadi
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error",
         "-framerate", str(FPS), "-i", str(tmp / "f_%04d.png"),
         "-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=44100",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-r", "25",
         "-c:a", "aac", "-b:a", "32k", "-shortest",
         "-movflags", "+faststart", str(out_mp4)],
        check=True, timeout=240,
    )
    return out_mp4


# ---------------------------------------------------------------------- Telegram
def telegram_api(method: str, data: dict, files: dict | None = None) -> dict:
    if not TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN topilmadi: workflow (.yml) env bo'limiga "
            "TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }} qo'shing"
        )
    if not CHAT:
        raise RuntimeError("CHAT bo'sh: workflow env ichida CHAT ko'rsating")
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    resp = requests.post(url, data=data, files=files, timeout=300)
    try:
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"Telegram javobi JSON emas: HTTP {resp.status_code}") from exc
    if not resp.ok or not payload.get("ok"):
        raise RuntimeError(f"Telegram {method} xatosi: {payload.get('description', resp.status_code)}")
    return payload


def send_text(text: str) -> None:
    telegram_api("sendMessage", {"chat_id": CHAT, "text": text, "disable_web_page_preview": "true"})


def split_caption(text: str, limit: int = 1024) -> tuple[str, str]:
    """Telegram izohi 1024 belgigacha (UTF-16 birligida). Ortig'i alohida qaytariladi."""
    size = lambda t: len(t.encode("utf-16-le")) // 2
    if size(text) <= limit:
        return text, ""
    end = min(len(text), limit)
    while size(text[:end]) > limit:
        end -= 1
    pos = max(text.rfind("\n", 0, end), text.rfind(", ", 0, end) + 1)
    if pos <= 0:
        pos = end
    return text[:pos].rstrip(), text[pos:].strip()


def send_video(path: Path, caption: str, size: tuple[int, int]) -> None:
    with path.open("rb") as f:
        telegram_api(
            "sendVideo",
            {"chat_id": CHAT, "caption": caption, "width": size[0], "height": size[1],
             "supports_streaming": "true"},
            {"video": (path.name, f, "video/mp4")},
        )


def send_photo(path: Path, caption: str) -> None:
    with path.open("rb") as f:
        telegram_api("sendPhoto", {"chat_id": CHAT, "caption": caption}, {"photo": f})


# ------------------------------------------------------------------------ holat
STATE = ROOT / "state" / "state.json"
CHECK_MIN = 25


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state), encoding="utf-8")


# -------------------------------------------------------------------------- main
def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    state = load_state()
    # jadval har 5 daqiqada uyg'otadi, tekshiruv esa har 25 daqiqada bajariladi
    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and now.timestamp() - state.get("checked", 0) < (CHECK_MIN - 1) * 60:
        log("25 daqiqa hali o'tmadi.")
        return 0
    districts = load_districts()

    frames_by_radar = {rid: get_frames(rid, now) for rid in RADARS}
    slots = pick_slots(frames_by_radar)
    if not slots:
        raise RuntimeError(
            "Radar kadrlari topilmadi. output/frames_*.txt faylini tekshiring "
            "(API javob formati o'zgargan bo'lishi mumkin)."
        )

    # har bir slot uchun har bir radardan eng yaqin kadr
    selection = {
        slot: {rid: nearest_frame(fr, slot) for rid, fr in frames_by_radar.items()}
        for slot in slots
    }

    xr, yr = radar_tile_range()
    jobs = [
        (rid, stamp, x, y)
        for slot, per in selection.items()
        for rid, stamp in per.items() if stamp
        for x in xr for y in yr
    ]
    log(f"Tile so'rovlari: {len(jobs)}")
    tiles: dict = {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        for (rid, stamp, x, y), img in pool.map(fetch_radar_tile, jobs):
            tiles.setdefault((rid, stamp), {})[(x, y)] = img
    got = sum(1 for d in tiles.values() for im in d.values() if im is not None)
    log(f"Olingan tile: {got}/{len(jobs)}")
    if got == 0:
        raise RuntimeError("Birorta ham radar tile olinmadi (tile manzili o'zgargan bo'lishi mumkin).")

    static = {rid: static_pixels([t for (r, _), t in tiles.items() if r == rid]) for rid in RADARS}
    for (rid, _), t in tiles.items():
        remove_clutter(rid, t, static[rid])

    base = build_basemap(districts)

    frames_img: list[Image.Image] = []
    used_slots: list[datetime] = []
    slot_layers: list[list] = []
    for slot in slots:
        layers = []
        for rid, stamp in selection[slot].items():
            t = tiles.get((rid, stamp)) if stamp else None
            if t and any(im is not None for im in t.values()):
                layers.append(radar_layer(t))
        if not layers:
            continue
        frames_img.append(draw_frame(base, layers, slot))
        used_slots.append(slot)
        slot_layers.append(layers)
    if not frames_img:
        raise RuntimeError("Animatsiya uchun kadr yig'ilmadi.")

    last_slot = used_slots[-1]
    frames_img[-1].save(OUT / "radar_last.png")

    # tahlil: oxirgi kadr
    last_tiles = {
        rid: tiles[(rid, stamp)]
        for rid, stamp in selection[last_slot].items()
        if stamp and (rid, stamp) in tiles
    }
    zones = strong_zones(last_tiles, districts)
    rain = strong_zones(last_tiles, districts, -100)
    latest = max(f[-1][0] for f in frames_by_radar.values() if f)
    stale_min = int((now - latest).total_seconds() // 60)
    rain = {i: z for i, z in rain.items() if is_main(z)}
    zones = {i: z for i, z in zones.items() if i in rain}
    message = zones_message(rain, zones, districts, last_slot, stale_min)
    log(message)
    state["checked"] = now.timestamp()
    if not rain or state.get("sent_slot") == last_slot.isoformat():
        save_state(state)
        log("Radarda yangi belgi yo'q, xabar yuborilmadi.")
        return 0

    mp4 = OUT / "radar_60min.mp4"
    video_error = None
    try:
        times = [sl.astimezone(TZ).strftime("%H:%M") for sl in used_slots]
        video = make_video(frames_img, mp4, zoom_frames(base, slot_layers, rain, zones, districts, times))
        first = used_slots[0].astimezone(TZ).strftime("%H:%M")
        lastt = last_slot.astimezone(TZ).strftime("%H:%M")
        caption, rest = split_caption(f"📡 Animatsiya: {first}–{lastt}\n{message}")
        ratio = VIDEO_WIDTH / frames_img[0].width
        send_video(video, caption, (VIDEO_WIDTH, int(frames_img[0].height * ratio) // 2 * 2))
        log("Video va izoh yuborildi.")
    except Exception as exc:  # noqa: BLE001
        video_error = exc
        log(f"Video xatosi: {exc}")
        caption, rest = split_caption(message)
        try:
            send_photo(OUT / "radar_last.png", caption)
        except Exception as exc2:  # noqa: BLE001
            log(f"Rasm yuborilmadi: {exc2}")
            rest = message

    if rest:  # faqat izohga sig'magan qism
        send_text(rest)
    state["sent_slot"] = last_slot.isoformat()
    save_state(state)

    report = {
        "checked_at_tashkent": datetime.now(TZ).isoformat(timespec="seconds"),
        "frames_in_animation": len(frames_img),
        "window": [used_slots[0].isoformat(), last_slot.isoformat()],
        "strong_dbz": STRONG_DBZ,
        "strong_districts": [
            {"region": districts[i]["region"], "name": districts[i]["name"], **z} for i, z in zones.items()
        ],
        "video_error": str(video_error) if video_error else None,
    }
    (OUT / "run_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 1 if video_error else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "error.txt").write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
        log(f"ERROR: {type(exc).__name__}: {exc}")
        raise
