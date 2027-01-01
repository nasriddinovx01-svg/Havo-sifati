#!/usr/bin/env python3
"""radar.meteo.uz: oxirgi 60 daqiqalik radar animatsiyasi + kuchli yog'in zonalari.

Nomlar va chegaralar faqat districts.json va regions.json dan olinadi. Musiqa: radar.mp3.

Brauzer ishlatilmaydi: sayt o'zi ishlatadigan ochiq API dan to'g'ridan-to'g'ri
foydalaniladi:
  GET /api/radars/{radar}/frames?product=DBZH_l_cappi&date=YYYY-MM-DD
  GET /api/tiles/{radar}/{product}/{YYYY-MM-DDTHH-MM-SS}/{z}/{x}/{y}.png
Telegramga bitta xabar ketadi: MP4 video + izohida kuchli yog'in zonalari.
"""
from __future__ import annotations

import json
import math
import random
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
from PIL import Image, ImageDraw, ImageFilter, ImageFont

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
ALPHA_MIN = int(os.getenv("ALPHA_MIN", "90"))      # kuchsiz aks-sado shaffofroq chiziladi (avval 200 edi)
COLOR_TOL = float(os.getenv("COLOR_TOL", "90"))    # legenda rangiga moslik (avval 70)
MAIN_PIXELS = int(os.getenv("MAIN_PIXELS", "6"))   # "asosiy bulut" uchun minimal piksel (avval 15)
MAIN_DBZ = float(os.getenv("MAIN_DBZ", "10"))      # "asosiy bulut" uchun minimal dBZ (avval 20)
# Farg'ona vodiysi (diagnostika uchun): lon_min, lat_min, lon_max, lat_max
VALLEY_BOX = (70.3, 39.8, 73.7, 41.5)
VALLEY_KEY = "__vodiy__"
WEST_KEY = "__garb__"
WEST_NAMES = ("qoraqalpog", "karakalpak", "xorazm", "khorezm")  # bitta ko'rinishda ko'rsatiladi
VALLEY_LABEL = "Farg'ona vodiysi"
VALLEY_NAMES = ("namangan", "andij", "farg", "ferg")        # Farg'ona vodiysi viloyatlari (normallashgan nomlar)
TOL_S = int(os.getenv("FRAME_TOL_S", "450"))        # slotga moslash: +-7.5 daqiqa (avval 150 sek edi)
HOLD_S = int(os.getenv("FRAME_HOLD_S", "900"))      # kadr yo'q bo'lsa radarning oldingi kadri (15 daqiqagacha) ushlab turiladi
KEEP_MIN_PIXELS = int(os.getenv("CLUTTER_KEEP_MIN_PX", "40"))  # kuchli aks-sado "haqiqiy" bo'lishi uchun minimal kattalik
ROUGH_DB = float(os.getenv("ROUGH_DB", "10"))       # qo'shni piksellar orasidagi o'rtacha dBZ farqi (soxta dog' belgisi)
ROUGH_MAX_PIXELS = int(os.getenv("ROUGH_MAX_PX", "150"))
SUSPECT_REGIONS = os.getenv("SUSPECT_REGIONS", "qashqadaryo,navoiy")  # soxta signal ko'p chiqadigan viloyatlar
SUSPECT_MIN_PIXELS = int(os.getenv("SUSPECT_MIN_PX", "60"))           # shu viloyatlarda bundan kichik dog'lar o'chiriladi
VIDEO_WIDTH = int(os.getenv("VIDEO_WIDTH", "1280"))
MUSIC_VOLUME = float(os.getenv("MUSIC_VOLUME", "0.25"))  # radar.mp3 ovoz balandligi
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


REGION_FULL: dict[str, str] = {}  # regions.json: name -> full


def _polys_of(geom: dict) -> list:
    gtype, coords = geom.get("type"), geom.get("coordinates")
    if gtype == "Polygon":
        return [coords]
    if gtype == "MultiPolygon":
        return coords
    return []


def _read_features(name: str) -> list:
    path = ROOT / name
    if not path.exists():
        raise RuntimeError(f"{name} topilmadi ({path})")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
        raise RuntimeError(f"{name} GeoJSON FeatureCollection formatida emas")
    return data["features"]


def load_regions() -> list[dict]:
    """regions.json: viloyat nomlari ('full' maydoni) va chegaralari. Nomlarga hech narsa qo'shilmaydi."""
    regs = []
    REGION_FULL.clear()
    for f in _read_features("regions.json"):
        props = f.get("properties") or {}
        name = str(props.get("name") or "").strip()
        full = str(props.get("full") or "").strip()
        polys = _polys_of(f.get("geometry") or {})
        if not name or not full or not polys:
            raise RuntimeError(f"regions.json: noto'g'ri obyekt: {props}")
        REGION_FULL[name] = full
        regs.append({"name": name, "full": full, "polys": polys})
    log(f"regions.json: {len(regs)} viloyat")
    return regs


def _label_point(polys: list, props: dict) -> tuple[float, float]:
    """Tuman nomi yoziladigan nuqta: eng katta konturning og'irlik markazi (ichida bo'lsa)."""
    best = None
    for poly in polys:
        ring = poly[0]
        a = cx = cy = 0.0
        n = len(ring)
        for i in range(n):
            x1, y1 = ring[i][0], ring[i][1]
            x2, y2 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
            cr = x1 * y2 - x2 * y1
            a += cr
            cx += (x1 + x2) * cr
            cy += (y1 + y2) * cr
        a /= 2.0
        if abs(a) < 1e-12:
            continue
        if best is None or abs(a) > best[0]:
            best = (abs(a), cx / (6 * a), cy / (6 * a), ring)
    if best:
        _, x, y, ring = best
        if points_in_ring(np.array([x]), np.array([y]), ring)[0]:
            return x, y
    if isinstance(props.get("lon"), (int, float)) and isinstance(props.get("lat"), (int, float)):
        return float(props["lon"]), float(props["lat"])
    ring = polys[0][0]
    return ring[0][0], ring[0][1]


def load_districts() -> list[dict]:
    """districts.json: tuman nomi ('name') va viloyati ('region') aynan fayldagidek olinadi."""
    feats = []
    for f in _read_features("districts.json"):
        props = f.get("properties") or {}
        polys = _polys_of(f.get("geometry") or {})
        if not polys:
            continue
        name = str(props.get("name") or "").strip()
        region = str(props.get("region") or "").strip()
        if not name or not region:
            raise RuntimeError(f"districts.json: name/region yo'q: {props}")
        xs = [p[0] for poly in polys for p in poly[0]]
        ys = [p[1] for poly in polys for p in poly[0]]
        if not xs:
            continue
        if max(map(abs, xs)) > 180 or max(map(abs, ys)) > 90:
            raise RuntimeError("districts.json koordinatalari lon/lat (EPSG:4326) emas")
        feats.append({
            "name": name,
            "region": region,
            "props": props,
            "polys": polys,
            "bounds": (min(xs), min(ys), max(xs), max(ys)),
            "center": _label_point(polys, props),
        })

    unknown = sorted({f["region"] for f in feats} - set(REGION_FULL))
    if unknown:
        raise RuntimeError(f"districts.json dagi viloyatlar regions.json da topilmadi: {unknown}")
    count: dict[str, int] = {}
    for f in feats:
        count[f["region"]] = count.get(f["region"], 0) + 1
    for f in feats:
        # viloyatda bitta birlik bo'lsa (Toshkent shahri) u tuman emas: viloyat nomi yoziladi
        f["single"] = count[f["region"]] == 1
        f["title"] = REGION_FULL[f["region"]] if f["single"] else f["name"]
    log(f"districts.json: {len(feats)} tuman")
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


def frame_for_slot(frames: list, slot: datetime):
    """Slotga eng yaqin kadr (+-TOL_S); bo'lmasa shu radarning slotdan oldingi eng so'nggi kadri (HOLD_S gacha)."""
    st = nearest_frame(frames, slot, TOL_S)
    if st:
        return st
    prev = [(dt, stamp) for dt, stamp in frames if 0 <= (slot - dt).total_seconds() <= HOLD_S]
    return max(prev)[1] if prev else None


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
# Namangan (radar4) Farg'ona vodiysini qoplaydi: vodiy radar markaziga juda yaqin, shuning uchun
# u yerda markaz atrofidagi tozalash radiusi kichik; boshqa radarlar uchun umumiy qiymat.
CLUTTER_KM_BY_RADAR = {"radar4": float(os.getenv("CLUTTER_KM_NAMANGAN", "8"))}
# Shu dBZ dan kuchli aks-sado haqiqiy yog'in hisoblanadi va hech qachon "soxta" deb o'chirilmaydi
KEEP_DBZ = float(os.getenv("CLUTTER_KEEP_DBZ", "25"))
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


def _norm(name: str) -> str:
    return re.sub(r"[^a-z]", "", str(name).lower())


def px_to_lonlat(x: float, y: float, z: int | None = None) -> tuple[float, float]:
    n = (2 ** (RADAR_Z if z is None else z)) * 256
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n))))
    return lon, lat


def suspect_areas(districts: list[dict]) -> list[dict]:
    names = [_norm(n) for n in SUSPECT_REGIONS.split(",") if n.strip()]
    return [d for d in districts if any(_norm(d["region"]).startswith(n) for n in names)]


def in_areas(lon: float, lat: float, areas: list[dict]) -> bool:
    a, b = np.array([lon]), np.array([lat])
    for d in areas:
        x0, y0, x1, y1 = d["bounds"]
        if not (x0 <= lon <= x1 and y0 <= lat <= y1):
            continue
        for poly in d["polys"]:
            ins = points_in_ring(a, b, poly[0])
            for hole in poly[1:]:
                ins &= ~points_in_ring(a, b, hole)
            if ins.any():
                return True
    return False


def remove_clutter(rid: str, tiles: dict, static: set = frozenset(), suspect: list | None = None) -> None:
    """Soxta aks-sadolarni o'chiradi: mayda dog'lar, radar markazi atrofi, doimiy piksellar,
    "g'adir-budir" (ranglari tartibsiz) mayda dog'lar va Qashqadaryo/Navoiydagi mayda dog'lar.
    Katta (>= KEEP_MIN_PIXELS) va kuchli (>= KEEP_DBZ) bo'lsa, haqiqiy yog'in deb saqlanadi."""
    suspect = suspect or []
    arrays = {k: np.array(im) for k, im in tiles.items() if im is not None}
    dbz_maps = {k: tile_dbz(im) for k, im in tiles.items() if im is not None}
    removed_total = kept_total = 0
    reasons = {"mayda": 0, "markaz": 0, "doimiy": 0, "g'adir": 0, "hudud": 0}
    echo = set()
    for (tx, ty), a in arrays.items():
        ys, xs = np.nonzero(a[..., 3] > 0)
        echo.update(zip((xs + tx * 256).tolist(), (ys + ty * 256).tolist()))
    lon, lat = RADAR_POS[rid]
    cx, cy = lonlat_to_px(lon, lat, RADAR_Z)
    km_px = 156.543 * math.cos(math.radians(lat)) / 2 ** RADAR_Z
    r2 = (CLUTTER_KM_BY_RADAR.get(rid, CLUTTER_KM) / km_px) ** 2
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
        size = len(comp)
        near = sum((x - cx) ** 2 + (y - cy) ** 2 <= r2 for x, y in comp)
        fixed = size <= 150 and sum(p in static for p in comp) >= 0.6 * size
        vals = {}
        for x, y in comp:
            v = dbz_maps[(x // 256, y // 256)][y % 256, x % 256]
            if v == v:
                vals[(x, y)] = float(v)
        cmax = max(vals.values(), default=0.0)
        strong_real = size >= KEEP_MIN_PIXELS and cmax >= KEEP_DBZ

        why = None
        if size < SPECKLE:
            why = "mayda"
        elif not strong_real and near >= 0.8 * size:
            why = "markaz"
        elif not strong_real and fixed:
            why = "doimiy"
        elif size <= ROUGH_MAX_PIXELS and vals:
            diffs = [abs(v - vals[n]) for (x, y), v in vals.items()
                     for n in ((x + 1, y), (x, y + 1)) if n in vals]
            if diffs and sum(diffs) / len(diffs) >= ROUGH_DB:
                why = "g'adir"
        if why is None and suspect and size < SUSPECT_MIN_PIXELS:
            mx = sum(x for x, _ in comp) / size
            my = sum(y for _, y in comp) / size
            clon, clat = px_to_lonlat(mx, my)
            if in_areas(clon, clat, suspect):
                why = "hudud"
        if why:
            reasons[why] += size
            removed_total += size
            for x, y in comp:
                arrays[(x // 256, y // 256)][y % 256, x % 256, 3] = 0
        else:
            kept_total += size
    for k, a in arrays.items():
        tiles[k] = Image.fromarray(a, "RGBA")
    if removed_total:
        det = ", ".join(f"{k}={v}" for k, v in reasons.items() if v)
        log(f"  {rid}: tozalashda {removed_total} piksel o'chirildi ({det}), {kept_total} saqlandi")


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
    ok = (alpha >= ALPHA_MIN) & (dist.min(-1) <= COLOR_TOL)
    dbz = np.where(ok, LEG_DBZ[idx], np.nan)
    return dbz


def valley_diag(stage: str, tiles_by_radar: dict) -> None:
    """Farg'ona vodiysi qutisida har bir radar bo'yicha aks-sado piksellari sonini loglaydi."""
    x0, y0, x1, y1 = VALLEY_BOX
    for rid, tiles in tiles_by_radar.items():
        raw = valid = strong = 0
        mx = 0.0
        for (x, y), img in tiles.items():
            if img is None:
                continue
            a = np.asarray(img)[..., 3]
            dbz = tile_dbz(img)
            py, px = np.mgrid[0:img.height, 0:img.width]
            lon, lat = tile_px_to_lonlat(RADAR_Z, x, y, px, py, img.width)
            m = (lon >= x0) & (lon <= x1) & (lat >= y0) & (lat <= y1)
            raw += int(((a > 0) & m).sum())
            v = m & ~np.isnan(dbz)
            valid += int(v.sum())
            if v.any():
                mx = max(mx, float(np.nanmax(dbz[v])))
        log(f"  [vodiy:{stage}] {rid} ({RADARS[rid]}): xom={raw}, dBZ o'qildi={valid}, max={mx:.0f}")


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
        # vodiy tumanlari mayda: 1 piksel ham hisobga olinadi, saralash butun vodiy bo'yicha (main_zones)
        if n >= (1 if in_valley(f["region"]) else MIN_PIXELS):
            elon, elat = plon[inside], plat[inside]
            box = [float(elon.min()), float(elat.min()), float(elon.max()), float(elat.max())]
            result[i] = {"pixels": n, "max": float(pd[inside].max()), "box": box,
                         "score": float(np.clip(pd[inside] - 10, 1, None).sum())}
    return result


def region_lines(zones: dict, districts: list[dict]) -> str:
    groups: dict[str, list] = {}
    for i, z in zones.items():
        groups.setdefault(districts[i]["region"], []).append((z["score"], districts[i]))
    lines = []
    for region in sorted(groups, key=lambda r: -sum(s for s, _ in groups[r])):
        items = sorted(groups[region], key=lambda t: -t[0])
        label = region_label(region)
        if all(f["single"] for _, f in items):
            lines.append(f"📍 {label}")
        else:
            names = ", ".join(f["title"] for _, f in items)
            lines.append(f"📍 {label}: {names}")
    return "\n".join(lines)


def is_main(z: dict) -> bool:
    """Asosiy namli bulut: yetarlicha katta va juda kuchsiz emas."""
    return z["pixels"] >= MAIN_PIXELS and z["max"] >= MAIN_DBZ


def in_valley(region: str) -> bool:
    return _norm(region).startswith(VALLEY_NAMES)


def main_zones(zones: dict, districts: list[dict]) -> dict:
    """Vodiy tashqarisida har bir tuman alohida, vodiyda esa uchala viloyat yig'indisi tekshiriladi."""
    valley = {i: z for i, z in zones.items() if in_valley(districts[i]["region"])}
    out = {i: z for i, z in zones.items() if i not in valley and is_main(z)}
    if valley and is_main({"pixels": sum(z["pixels"] for z in valley.values()),
                           "max": max(z["max"] for z in valley.values())}):
        out.update(valley)
    return out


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
    """Viloyat nomi aynan regions.json dagi 'full' maydonidan olinadi. Hech narsa qo'shilmaydi."""
    return REGION_FULL.get(region, region)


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
# Yaqinlashtirilgan ko'rinishda tashqi xarita ishlatilmaydi: hammasi districts.json va
# regions.json dan chiziladi, shuning uchun nomlar va chegaralar faqat shu fayllarga mos.
REGION_COLORS = [(222, 235, 214), (236, 226, 205), (214, 230, 236), (238, 218, 222),
                 (225, 222, 240), (240, 236, 204), (213, 236, 226)]
MAP_BG = (228, 233, 238)


class VMap:
    def __init__(self, districts: list[dict], regions: list[dict]):
        ox, oy, _, _ = canvas_geometry()

        def pr(ring):
            out = []
            for p in ring:
                x, y = lonlat_to_px(p[0], p[1], BASE_Z)
                out.append((x - ox, y - oy))
            return out

        def pbox(rings):
            pts = [p for poly in rings for p in poly[0]]
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            return (min(xs), min(ys), max(xs), max(ys))

        names = list(REGION_FULL)
        self.d = []
        for i, f in enumerate(districts):
            rings = [[pr(r) for r in poly] for poly in f["polys"]]
            bx = pbox(rings)
            cx, cy = pr([f["center"]])[0]
            ridx = names.index(f["region"]) if f["region"] in names else 0
            j = (i % 3 - 1) * 7
            fill = tuple(max(0, min(255, c + j)) for c in REGION_COLORS[ridx % len(REGION_COLORS)]) + (255,)
            self.d.append({"idx": i, "title": f["title"], "rings": rings, "pbox": bx, "c": (cx, cy),
                           "area": (bx[2] - bx[0]) * (bx[3] - bx[1]), "fill": fill,
                           "holes": any(len(p) > 1 for p in rings)})
        self.fill_order = sorted(self.d, key=lambda x: not x["holes"])
        self.r = []
        for reg in regions:
            rings = [[pr(r) for r in poly] for poly in reg["polys"]]
            self.r.append({"rings": rings, "pbox": pbox(rings)})

    @staticmethod
    def _vis(pbox, box) -> bool:
        return not (pbox[2] < box[0] or pbox[0] > box[2] or pbox[3] < box[1] or pbox[1] > box[3])

    def render_bg(self, box: tuple, w: int, h: int) -> Image.Image:
        left, upper, right, lower = box
        s = w / (right - left)
        img = Image.new("RGBA", (w, h), MAP_BG + (255,))
        d = ImageDraw.Draw(img)

        def tp(ring):
            return [((x - left) * s, (y - upper) * s) for x, y in ring]

        for dist in self.fill_order:
            if not self._vis(dist["pbox"], box):
                continue
            for poly in dist["rings"]:
                d.polygon(tp(poly[0]), fill=dist["fill"])
                for hole in poly[1:]:
                    d.polygon(tp(hole), fill=MAP_BG + (255,))
        return img

    def render_fg(self, box: tuple, w: int, h: int, hi: set, strong: dict, ss: int = 1) -> Image.Image:
        """Chegaralar (tuman: ingichka, viloyat: qalin), yog'inli tumanlar va barcha tuman nomlari."""
        left, upper, right, lower = box
        s = w / (right - left)
        k = s * ss
        img = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)

        def tp(ring):
            pts = [((x - left) * k, (y - upper) * k) for x, y in ring]
            return pts + pts[:1]

        vis = [x for x in self.d if self._vis(x["pbox"], box)]
        for dist in vis:
            for poly in dist["rings"]:
                for ring in poly:
                    if len(ring) > 1:
                        d.line(tp(ring), fill=(110, 115, 125, 255), width=max(1, round(1.3 * ss)))
        for reg in self.r:
            if not self._vis(reg["pbox"], box):
                continue
            for poly in reg["rings"]:
                for ring in poly:
                    if len(ring) > 1:
                        d.line(tp(ring), fill=(45, 50, 65, 255), width=max(2, round(3.5 * ss)))
        for dist in vis:
            if dist["idx"] in hi:
                color = (150, 0, 150, 255) if dist["idx"] in strong else (40, 90, 200, 255)
                for poly in dist["rings"]:
                    d.line(tp(poly[0]), fill=color, width=max(2, round(4 * ss)))

        if s >= 1.0:  # juda uzoqda nomlar chizilmaydi
            fs = int(min(19, max(11, 9 + 2.5 * s))) * ss
            fnt = font(fs, True)
            placed: list = []
            for dist in sorted(vis, key=lambda x: (x["idx"] not in hi, -x["area"])):
                cx, cy = (dist["c"][0] - left) * k, (dist["c"][1] - upper) * k
                if not (0 <= cx < w * ss and 0 <= cy < h * ss):
                    continue
                text = dist["title"]
                tw = d.textlength(text, font=fnt)
                dw = (dist["pbox"][2] - dist["pbox"][0]) * k
                if dist["idx"] not in hi and tw > dw * 1.8:
                    continue
                rect = (cx - tw / 2 - 3 * ss, cy - fs / 2 - 2 * ss, cx + tw / 2 + 3 * ss, cy + fs / 2 + 2 * ss)
                if any(not (rect[2] < p[0] or rect[0] > p[2] or rect[3] < p[1] or rect[1] > p[3]) for p in placed):
                    continue
                placed.append(rect)
                d.text((cx - tw / 2, cy - fs * 0.62), text, font=fnt, fill=(25, 30, 40, 255),
                       stroke_width=max(2, 2 * ss), stroke_fill=(255, 255, 255, 255))
        if ss > 1:
            img = img.resize((w, h), Image.LANCZOS)
        return img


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


def zoom_frames(base: Image.Image, slot_layers: list, zones: dict, strong: dict, districts: list[dict],
                times: list | None = None, regions: list | None = None) -> list:
    """Yog'in belgisi bor (ko'pi bilan 4 ta) viloyatga silliq yaqinlashadi, o'sha yerda
    60 daqiqalik radar animatsiyasini ijro etadi, oxirgi kadrda to'xtaydi va uzoqlashadi.
    Yaqinlashtirilgan xarita districts.json / regions.json dan chiziladi: ko'rinib turgan
    BARCHA tumanlarning chegarasi va nomi (JSON dagidek) chiqadi.

    Qaytaradi: [(kadr, necha_marta_takrorlanadi), ...]
    """
    if not zones or not slot_layers:
        return []
    ox, oy, w, h = canvas_geometry()
    times = times or [""] * len(slot_layers)
    vm = VMap(districts, regions or [])

    def composite(layers: list) -> Image.Image:
        img = base.convert("RGBA")
        for layer in layers:
            img = Image.alpha_composite(img, layer)
        return img

    full_first = composite(slot_layers[0]).convert("RGB")
    full_last = composite(slot_layers[-1]).convert("RGB")

    def px(lon, lat):
        x, y = lonlat_to_px(lon, lat, BASE_Z)
        return x - ox, y - oy

    def compose(box, layers, hi, bg=None, fg=None, ss=1) -> Image.Image:
        img = bg if bg is not None else vm.render_bg(box, w, h)
        for layer in layers:
            img = Image.alpha_composite(img, layer.resize((w, h), Image.NEAREST, box=box))
        f = fg if fg is not None else vm.render_fg(box, w, h, hi, strong, ss)
        return Image.alpha_composite(img, f).convert("RGB")

    zones = main_zones(zones, districts) or zones
    groups: dict[str, list[int]] = {}
    for i in zones:
        r_ = districts[i]["region"]
        key = VALLEY_KEY if in_valley(r_) else WEST_KEY if _norm(r_).startswith(WEST_NAMES) else r_
        groups.setdefault(key, []).append(i)
    top = sorted(groups.items(), key=lambda g: (g[0] == VALLEY_KEY, g[0] == WEST_KEY, sum(zones[i].get("score", zones[i]["pixels"]) for i in g[1])),
                 reverse=True)[:4]  # signal bo'lsa: avval vodiy, keyin Qoraqalpog'iston va Xorazm

    out: list = []
    for region, ids in top:
        hi = set(ids)
        bx0, by0 = min(zones[i]["box"][0] for i in ids), min(zones[i]["box"][1] for i in ids)
        bx1, by1 = max(zones[i]["box"][2] for i in ids), max(zones[i]["box"][3] for i in ids)
        if region == VALLEY_KEY:  # Namangan, Andijon, Farg'ona bitta ko'rinishda: butun vodiy
            bx0, by0 = min(bx0, VALLEY_BOX[0]), min(by0, VALLEY_BOX[1])
            bx1, by1 = max(bx1, VALLEY_BOX[2]), max(by1, VALLEY_BOX[3])
        x0, y0 = px(bx0, by1)
        x1, y1 = px(bx1, by0)
        cw = min(w, max((x1 - x0) * 1.45, (y1 - y0) * 1.45 * w / h, 360))
        ch = cw * h / w
        left = min(max((x0 + x1) / 2 - cw / 2, 0), w - cw)
        upper = min(max((y0 + y1) / 2 - ch / 2, 0), h - ch)
        target = (left, upper, left + cw, upper + ch)

        if all(districts[i]["single"] for i in ids):
            names = ""
        else:
            names = ", ".join(districts[i]["title"] for i in sorted(ids, key=lambda i: -zones[i].get("score", 0))[:4])
        if region == VALLEY_KEY:
            area = VALLEY_LABEL
        elif region == WEST_KEY:
            area = " va ".join(sorted({region_label(districts[i]["region"]) for i in ids}))
        else:
            area = region_label(region)
        title = ("Kuchli yog'in" if any(i in strong for i in ids) else "Yog'in") + f" bo'lishi mumkin: {area}"

        def label(img: Image.Image, when: str) -> Image.Image:
            td = ImageDraw.Draw(img)
            td.rectangle((0, 0, w, 66), fill=(255, 255, 255))
            td.text((14, 8), title, font=font(24, True), fill=(180, 0, 0))
            if names:
                td.text((14, 40), names, font=font(17), fill=(20, 24, 30))
            if when:
                f = font(24, True)
                tw = td.textlength(when, font=f)
                td.text((w - tw - 14, 8), when, font=f, fill=(20, 24, 30))
            return img

        # 1) yaqinlashish (animatsiyaning birinchi vaqtidagi radar ustida)
        steps = [compose(_lerp_box(target, _ease(n / ZOOM_STEPS), w, h), slot_layers[0], hi)
                 for n in range(1, ZOOM_STEPS + 1)]
        out.append((Image.blend(full_first, steps[0], 0.5), 1))
        out += [(im, 1) for im in steps]

        # 2) yaqinlashtirilgan ko'rinishda butun animatsiya ijro etiladi
        bg = vm.render_bg(target, w, h)
        fg = vm.render_fg(target, w, h, hi, strong, ss=2)
        zoomed = [label(compose(target, layers, hi, bg, fg), when) for layers, when in zip(slot_layers, times)]
        for a_ in (0.33, 0.66):
            out.append((Image.blend(steps[-1], zoomed[0], a_), 1))
        for im in zoomed[:-1]:
            out.append((im, MAIN_HOLD))
        out.append((zoomed[-1], max(MAIN_HOLD, int(ZOOM_HOLD_S * FPS))))

        # 3) uzoqlashish (oxirgi vaqtdagi radar ustida)
        back = [compose(_lerp_box(target, _ease(1 - n / ZOOM_STEPS), w, h), slot_layers[-1], hi)
                for n in range(1, ZOOM_STEPS + 1)]
        out += [(im, 1) for im in back]
        out.append((Image.blend(back[-1], full_last, 0.5), 1))
        out.append((full_last, 3))
    return out


# ------------------------------------------------------------------- kirish qismi
INTRO = os.getenv("INTRO", "1") != "0"
INTRO_FRAMES = int(os.getenv("INTRO_FRAMES", "26"))  # FPS=10 da ~2.6 soniya
_IW, _IH = 1685, 1155


def find_logo() -> Path | None:
    env = os.getenv("LOGO_FILE", "").strip()
    cands = ([Path(env)] if env else []) + [ROOT / "logo.png", ROOT / "assets" / "logo.png", ROOT.parent / "logo.png"]
    return next((p for p in cands if p.is_file()), None)


def _radar_icon(d: int, lead: float) -> Image.Image:
    """Doppler radar belgisi: halqalar, yog'in aksi va aylanuvchi nur (lead - nur burchagi)."""
    S = 2
    n = d * S
    c = n / 2
    R = n / 2 - 6 * S
    ring = (120, 200, 235)
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    mask = Image.new("L", (n, n), 0)
    ImageDraw.Draw(mask).ellipse((c - R, c - R, c + R, c + R), fill=255)
    ImageDraw.Draw(im).ellipse((c - R, c - R, c + R, c + R), fill=(10, 40, 70, 235))
    rnd = random.Random(7)
    blobs = [(-0.45, -0.30, 0.20, (2, 253, 2)), (-0.35, -0.22, 0.11, (253, 248, 2)), (-0.30, -0.18, 0.05, (253, 0, 0)),
             (0.40, 0.20, 0.22, (1, 159, 244)), (0.34, 0.14, 0.12, (2, 253, 2)), (0.30, 0.10, 0.06, (253, 149, 0)),
             (0.10, -0.55, 0.14, (4, 233, 231)), (0.08, -0.52, 0.07, (1, 197, 1)),
             (-0.20, 0.50, 0.13, (2, 253, 2)), (-0.22, 0.52, 0.06, (253, 248, 2))]
    echo = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    e = ImageDraw.Draw(echo)
    for bx, by, br, col in blobs:
        for _ in range(14):
            ox, oy = rnd.uniform(-br, br) * 0.7, rnd.uniform(-br, br) * 0.7
            r = br * rnd.uniform(0.35, 0.75) * R
            x, y = c + (bx + ox) * R, c + (by + oy) * R
            e.ellipse((x - r, y - r, x + r, y + r), fill=col + (215,))
    echo = echo.filter(ImageFilter.GaussianBlur(3 * S))
    echo.putalpha(Image.composite(echo.split()[3], Image.new("L", (n, n), 0), mask))
    im = Image.alpha_composite(im, echo)
    g = ImageDraw.Draw(im)
    for f in (0.25, 0.5, 0.75, 1.0):
        r = R * f
        g.ellipse((c - r, c - r, c + r, c + r), outline=ring + (170 if f < 1 else 255,), width=(2 if f < 1 else 5) * S)
    g.line((c - R, c, c + R, c), fill=ring + (110,), width=2 * S)
    g.line((c, c - R, c, c + R), fill=ring + (110,), width=2 * S)
    sweep = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    sg = ImageDraw.Draw(sweep)
    for i in range(70):
        a0 = lead - i
        sg.pieslice((c - R, c - R, c + R, c + R), a0 - 1.2, a0, fill=(120, 255, 200, int(150 * (1 - i / 70) ** 1.6)))
    sweep.putalpha(Image.composite(sweep.split()[3], Image.new("L", (n, n), 0), mask))
    im = Image.alpha_composite(im, sweep)
    g = ImageDraw.Draw(im)
    ex, ey = c + R * math.cos(math.radians(lead)), c + R * math.sin(math.radians(lead))
    g.line((c, c, ex, ey), fill=(190, 255, 225, 255), width=4 * S)
    g.ellipse((c - 9 * S, c - 9 * S, c + 9 * S, c + 9 * S), fill=(190, 255, 225, 255))
    return im.resize((d, d), Image.LANCZOS)


def _fade(layer: Image.Image, a: float) -> Image.Image:
    a = max(0.0, min(1.0, a))
    out = layer.copy()
    out.putalpha(out.split()[3].point(lambda v: int(v * a)))
    return out


def intro_sequence(size: tuple[int, int]) -> list:
    """Videoning boshiga qo'yiladigan kirish animatsiyasi: [(kadr, takror), ...]."""
    if not INTRO:
        return []
    try:
        W, H = _IW, _IH
        top, bot = np.array([6, 20, 42], np.float32), np.array([16, 66, 104], np.float32)
        t = np.linspace(0, 1, H, dtype=np.float32)[:, None, None]
        grad = (top + (bot - top) * t) * np.ones((1, W, 1), np.float32)
        bg = Image.fromarray(grad.astype(np.uint8), "RGB").convert("RGBA")
        ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)
        for r in range(180, 1500, 150):
            od.ellipse((W / 2 - r, 500 - r, W / 2 + r, 500 + r), outline=(120, 200, 235, 22), width=2)
        bg = Image.alpha_composite(bg, ov)

        def text_layer(draw_fn) -> Image.Image:
            lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            draw_fn(ImageDraw.Draw(lay), lay)
            return lay

        def centered(d, y, txt, f, fill, shadow=True):
            tw = d.textlength(txt, font=f)
            x = (W - tw) / 2
            if shadow:
                d.text((x + 2, y + 3), txt, font=f, fill=(0, 0, 0, 120))
            d.text((x, y), txt, font=f, fill=fill)

        def top_fn(d, lay):
            centered(d, 62, "Oʻzgidromet | radar.meteo.uz", font(50, True), (255, 255, 255, 255))
            centered(d, 128, "(radar ma'lumoti)", font(28), (170, 215, 240, 255), shadow=False)

        def title_fn(d, lay):
            centered(d, 770, "Radar monitoringi", font(78, True), (255, 255, 255, 255))

        logo_path = find_logo()

        def bottom_fn(d, lay):
            f1, f2 = font(44, True), font(26)
            t1, t2 = "@kuzatuv_meteo", "(radar tahlili)"
            tw = max(d.textlength(t1, font=f1), d.textlength(t2, font=f2))
            lw, gap, y0 = (200 if logo_path else 0), 28, 910
            x0 = (W - (lw + (gap if lw else 0) + tw)) / 2
            if logo_path:
                lay.alpha_composite(Image.open(logo_path).convert("RGBA").resize((200, 200), Image.LANCZOS), (int(x0), y0))
            tx = x0 + lw + (gap if lw else 0)
            d.text((tx + 2, y0 + 55), t1, font=f1, fill=(0, 0, 0, 120))
            d.text((tx, y0 + 52), t1, font=f1, fill=(255, 255, 255, 255))
            d.text((tx, y0 + 112), t2, font=f2, fill=(170, 215, 240, 255))

        top_l, title_l, bottom_l = text_layer(top_fn), text_layer(title_fn), text_layer(bottom_fn)
        D = 470
        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        ImageDraw.Draw(glow).ellipse((W / 2 - D / 2 - 6, 249, W / 2 + D / 2 + 6, 255 + D + 6), fill=(80, 200, 255, 70))
        glow = glow.filter(ImageFilter.GaussianBlur(28))

        seq, n = [], max(12, INTRO_FRAMES)
        last = None
        for i in range(n):
            lead = -35 + i * 540.0 / n  # 1.5 marta aylanadi
            a_r = min(1.0, i / 6)
            icon = _radar_icon(D, lead)
            fr = Image.alpha_composite(bg, _fade(glow, a_r))
            fr.alpha_composite(_fade(icon, a_r), (int(W / 2 - D / 2), 255))
            fr = Image.alpha_composite(fr, _fade(top_l, i / 5))
            fr = Image.alpha_composite(fr, _fade(title_l, (i - 5) / 6))
            fr = Image.alpha_composite(fr, _fade(bottom_l, (i - 10) / 6))
            last = fr.convert("RGB")
            if last.size != size:
                last = last.resize(size, Image.LANCZOS)
            seq.append((last, 1))
        seq.append((last, 4))  # oxirgi kadr 0.5 s ushlab turiladi
        return seq
    except Exception as exc:  # noqa: BLE001
        log(f"Intro yasalmadi: {exc}")
        return []


# ------------------------------------------------------------------------ video
def find_music() -> Path | None:
    """radar.mp3 ni qidiradi: MUSIC_FILE, skript yonida, music/ papkasida."""
    cands = []
    env = os.getenv("MUSIC_FILE", "").strip()
    if env:
        cands.append(Path(env))
    cands += [ROOT / "radar.mp3", ROOT / "music" / "radar.mp3", ROOT.parent / "radar.mp3", Path.cwd() / "radar.mp3"]
    for p in cands:
        if p.is_file():
            return p
    return None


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
    seq = intro_sequence(frames[0].size) + seq
    n = 0
    for fr, count in seq:
        first = tmp / f"f_{n:04d}.png"
        fr.resize(size, Image.LANCZOS).save(first)
        n += 1
        for _ in range(count - 1):
            shutil.copyfile(first, tmp / f"f_{n:04d}.png")
            n += 1

    dur = n / FPS
    music = find_music()

    def run(with_music: bool, crf: int = 20, width: int = 0) -> None:
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(FPS), "-i", str(tmp / "f_%04d.png")]
        if with_music:
            cmd += ["-stream_loop", "-1", "-i", str(music),
                    "-af", f"volume={MUSIC_VOLUME},afade=t=in:st=0:d=1.5,afade=t=out:st={max(0.0, dur - 2.5):.2f}:d=2.5"]
        else:  # ovoz treki bo'lmasa Telegram MP4 ni GIF qilib ko'rsatadi
            cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=mono:sample_rate=44100"]
        cmd += ["-map", "0:v", "-map", "1:a", "-t", f"{dur:.2f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p", "-r", "25",
                *(["-vf", f"scale={width}:-2"] if width else []),
                "-c:a", "aac", "-b:a", "128k" if with_music else "32k", "-ar", "44100",
                "-movflags", "+faststart", str(out_mp4)]
        subprocess.run(cmd, check=True, timeout=240)

    LIMIT = 48 * 1024 * 1024  # Telegram Bot API: video 50 MB gacha

    def encode(with_music: bool) -> None:
        # hajm katta bo'lsa siqish kuchaytiriladi va kenglik kamaytiriladi
        for crf, width in ((20, 0), (25, 0), (29, 1024), (33, 854)):
            run(with_music, crf, width)
            size = out_mp4.stat().st_size
            log(f"Video hajmi: {size / 1048576:.1f} MB (crf={crf}, kenglik={width or VIDEO_WIDTH})")
            if size <= LIMIT:
                return
        raise RuntimeError("video 48 MB dan kichik bo'lmadi")

    if music:
        try:
            encode(True)
            log(f"Musiqa qo'shildi: {music.name}")
            return out_mp4
        except Exception as exc:  # noqa: BLE001
            log(f"Musiqa bilan kodlash bo'lmadi ({exc}), ovozsiz urinib ko'riladi")
    else:
        log("radar.mp3 topilmadi, video ovozsiz")
    encode(False)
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
    regions = load_regions()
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
        slot: {rid: frame_for_slot(fr, slot) for rid, fr in frames_by_radar.items()}
        for slot in slots
    }

    for rid in RADARS:
        log(f"  [kadr] {rid} ({RADARS[rid]}) oxirgi slot kadri: {selection[slots[-1]][rid] or 'YOQ'}")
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

    last_raw = {}
    for (rid, stamp), t in tiles.items():
        last_raw.setdefault(rid, {})[stamp] = t
    valley_diag("tozalashdan oldin", {rid: d[max(d)] for rid, d in last_raw.items()})

    static = {rid: static_pixels([t for (r, _), t in tiles.items() if r == rid]) for rid in RADARS}
    suspect = suspect_areas(districts)
    for (rid, _), t in tiles.items():
        remove_clutter(rid, t, static[rid], suspect)

    last_clean = {}
    for (rid, stamp), t in tiles.items():
        last_clean.setdefault(rid, {})[stamp] = t
    valley_diag("tozalashdan keyin", {rid: d[max(d)] for rid, d in last_clean.items()})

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
    for i, z in sorted(rain.items(), key=lambda t: districts[t[0]]["region"]):
        log(f"  [zona] {districts[i]['region']}/{districts[i]['name']}: piksel={z['pixels']}, max={z['max']:.0f}, asosiy={is_main(z)}")
    latest = max(f[-1][0] for f in frames_by_radar.values() if f)
    stale_min = int((now - latest).total_seconds() // 60)
    rain = main_zones(rain, districts)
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
        video = make_video(frames_img, mp4, zoom_frames(base, slot_layers, rain, zones, districts, times, regions))
        first = used_slots[0].astimezone(TZ).strftime("%H:%M")
        lastt = last_slot.astimezone(TZ).strftime("%H:%M")
        caption, rest = split_caption(f"📡 Animatsiya: {first}–{lastt}\n{message}")
        ratio = VIDEO_WIDTH / frames_img[0].width
        send_video(video, caption, (VIDEO_WIDTH, int(frames_img[0].height * ratio) // 2 * 2))
        log("Video va izoh yuborildi.")
    except Exception as exc:  # noqa: BLE001
        video_error = exc
        import traceback
        log(f"Video xatosi: {type(exc).__name__}: {exc}")
        log(traceback.format_exc())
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
            {"region": region_label(districts[i]["region"]), "name": districts[i]["title"], **z} for i, z in zones.items()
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
