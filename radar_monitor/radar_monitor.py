#!/usr/bin/env python3
"""radar.meteo.uz monitoring: captures the four radar views and sends one report.

This version is an operational site/UI capture baseline. It does not pretend
that a screenshot is a georeferenced radar raster: district attribution and
60-minute radar animation require the site's actual time-frame data/API and
radar projection metadata, which this script records for the next integration.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from PIL import Image, ImageOps, ImageDraw
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

SITE = "https://radar.meteo.uz"
RADARS = ["Bekobod", "Urganch", "Buxoro (Vaisala)", "Namangan (Vaisala)"]
TZ = timezone(timedelta(hours=5))
ROOT = Path(__file__).resolve().parent
OUT = Path(os.getenv("OUTPUT_DIR", str(ROOT / "output")))
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT = (os.getenv("CHAT") or os.getenv("CHAT_ID") or "@kuzatuv_meteo").strip()
VIEWPORT = {"width": 1440, "height": 1000}
WAIT_MS = int(os.getenv("PAGE_WAIT_MS", "18000"))


def log(msg: str) -> None:
    print(msg, flush=True)


def inspect_geojson() -> dict:
    path = ROOT / "districts.json"
    if not path.exists():
        raise RuntimeError("radar_monitor/districts.json topilmadi")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
        raise RuntimeError("districts.json GeoJSON FeatureCollection formatida emas")
    return {
        "features": len(data["features"]),
        "named": sum(bool((f.get("properties") or {}).get("name")) for f in data["features"]),
    }


ALIASES = {
    "Bekobod": ["bekobod", "bekabad", "бекабад", "бекобод"],
    "Urganch": ["urganch", "urgench", "ургенч", "урганч"],
    "Buxoro (Vaisala)": ["buxoro", "bukhara", "бухара", "бухоро"],
    "Namangan (Vaisala)": ["namangan", "наманган"],
}


def norm(s: str) -> str:
    s = (s or "").replace("\u2019", "'").replace("\u02bb", "'").replace("\u2018", "'")
    return re.sub(r"\s+", " ", s).strip().casefold()


def keys_for(name: str) -> list[str]:
    return [norm(k) for k in ALIASES.get(name, [name.split()[0]])]


def score_text(text: str, name: str) -> int:
    """0 = no match, higher = better. Prefers exact, then 'Vaisala' variants."""
    t = norm(text)
    if not t:
        return 0
    if t == norm(name):
        return 100
    if not any(k in t for k in keys_for(name)):
        return 0
    wants_vaisala = "vaisala" in name.lower()
    has_vaisala = "vaisala" in t
    if wants_vaisala and has_vaisala:
        return 80
    if wants_vaisala != has_vaisala:
        return 30      # Buxoro vs Buxoro (Vaisala): weak match
    return 60


def dump_controls(page, path: Path) -> None:
    """Diagnostics: what selectors/buttons does the page really have?"""
    try:
        info = page.evaluate(
            """() => {
              const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
              const txt = e => (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
              return {
                url: location.href,
                selects: [...document.querySelectorAll('select')].map(s => ({
                  id: s.id, name: s.name, cls: s.className, visible: vis(s),
                  options: [...s.options].map(o => ({t: txt(o), v: o.value}))
                })),
                clickables: [...document.querySelectorAll(
                  'button,a,[role=button],[role=tab],[role=option],[role=combobox],[role=menuitem],li,label,.dropdown,.select')]
                  .filter(vis).map(e => ({tag: e.tagName, cls: String(e.className).slice(0, 60), t: txt(e)}))
                  .filter(x => x.t).slice(0, 150),
                iframes: [...document.querySelectorAll('iframe')].map(f => f.src),
              };
            }"""
        )
        path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"Sahifa boshqaruv elementlari yozildi: {path.name}")
    except Exception as exc:
        log(f"dump_controls xatosi: {exc}")


def try_select_native(page, name: str) -> bool:
    best = None  # (score, select_index, value)
    selects = page.locator("select")
    for i in range(selects.count()):
        try:
            options = selects.nth(i).locator("option").evaluate_all(
                "els => els.map(o => ({text: o.textContent || '', value: o.value}))"
            )
        except Exception:
            continue
        for o in options:
            sc = score_text(o["text"], name)
            if sc and (best is None or sc > best[0]):
                best = (sc, i, o["value"])
    if not best:
        return False
    _, i, value = best
    sel = selects.nth(i)
    try:
        sel.select_option(value=value, timeout=8000)
    except Exception:
        # hidden select: set value + fire events
        sel.evaluate(
            """(el, v) => { el.value = v;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true})); }""",
            value,
        )
    page.wait_for_timeout(1200)
    return True


def click_visible_match(page, name: str) -> bool:
    """Click the best visible element whose text matches the radar name."""
    cands = page.locator(
        "button, a, li, label, span, div, p, [role=button], [role=tab], [role=option], [role=menuitem]"
    )
    best = None
    count = min(cands.count(), 600)
    for i in range(count):
        el = cands.nth(i)
        try:
            if not el.is_visible():
                continue
            text = el.inner_text(timeout=300)
        except Exception:
            continue
        if len(text) > 60:      # skip big containers
            continue
        sc = score_text(text, name)
        if sc and (best is None or sc >= best[0]):
            best = (sc, el)
    if not best:
        return False
    best[1].click(timeout=5000)
    page.wait_for_timeout(1200)
    return True


def open_possible_dropdown(page) -> None:
    """Try common triggers that open a custom dropdown (all optional, short timeouts)."""
    for sel in (
        "[role=combobox]", "[aria-haspopup]", ".dropdown-toggle", ".select2-selection",
        ".v-select", ".ant-select", ".MuiSelect-select", "text=/radar/i",
    ):
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=2000)
                page.wait_for_timeout(500)
                return
        except Exception:
            continue


def choose_radar(page, name: str) -> None:
    errors = []
    for label, fn in (
        ("native select", lambda: try_select_native(page, name)),
        ("visible element", lambda: click_visible_match(page, name)),
        ("dropdown -> element", lambda: (open_possible_dropdown(page), click_visible_match(page, name))[1]),
    ):
        try:
            if fn():
                log(f"Radar tanlandi: {name} ({label})")
                return
        except Exception as exc:
            errors.append(f"{label}: {str(exc).splitlines()[0]}")
    raise RuntimeError(
        f"{name}: radarni tanlab bo'lmadi (sayt tuzilmasi o'zgargan bo'lishi mumkin). "
        f"debug_controls.json faylini tekshiring. {' | '.join(errors)}"
    )


def collect_network_log(page, path: Path) -> None:
    # Browser requests are captured by the event handler in main().
    path.write_text(json.dumps(NETWORK_EVENTS[-500:], ensure_ascii=False, indent=2), encoding="utf-8")


NETWORK_EVENTS: list[dict] = []


def capture_all() -> tuple[list[Path], list[str]]:
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(TZ).strftime("%Y%m%d_%H%M")
    shots: list[Path] = []
    failed: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport=VIEWPORT, device_scale_factor=1, timezone_id="Asia/Tashkent")
            page.on("request", lambda req: NETWORK_EVENTS.append({
                "kind": "request", "url": req.url, "resource_type": req.resource_type
            }) if any(k in req.url.lower() for k in ("radar", "wms", "wmts", "tile", "api", "map")) else None)
            page.on("response", lambda res: NETWORK_EVENTS.append({
                "kind": "response", "url": res.url, "status": res.status,
                "content_type": res.headers.get("content-type", "")
            }) if any(k in res.url.lower() for k in ("radar", "wms", "wmts", "tile", "api", "map")) else None)

            page.goto(SITE, wait_until="domcontentloaded", timeout=120000)
            page.wait_for_timeout(WAIT_MS)
            page.screenshot(path=str(OUT / "debug_initial.png"), full_page=True)
            dump_controls(page, OUT / "debug_controls.json")

            for radar in RADARS:
                slug = re.sub(r"[^a-z0-9]+", "_", radar.lower()).strip("_")
                try:
                    choose_radar(page, radar)
                    page.wait_for_timeout(WAIT_MS)
                    out = OUT / f"{stamp}_{slug}.png"
                    page.screenshot(path=str(out), full_page=True)
                    shots.append(out)
                    log(f"Captured: {radar} -> {out.name}")
                except Exception as exc:
                    # One bad radar must not kill the whole run.
                    failed.append(radar)
                    log(f"XATO ({radar}): {exc}")
                    try:
                        page.screenshot(path=str(OUT / f"debug_fail_{slug}.png"), full_page=True)
                        dump_controls(page, OUT / f"debug_controls_{slug}.json")
                    except Exception:
                        pass
        finally:
            browser.close()

    collect_network_log(None, OUT / "network_requests.json")
    if not shots:
        raise RuntimeError("Birorta ham radar tasviri olinmadi. debug_*.png/json fayllarini tekshiring.")
    return shots, failed


def make_contact_sheet(shots: list[Path]) -> Path:
    """One combined overview image; not a time animation or geo-mosaic."""
    thumbs = []
    for p in shots:
        im = Image.open(p).convert("RGB")
        im.thumbnail((900, 620))
        canvas = Image.new("RGB", (920, 670), "white")
        canvas.paste(im, ((920 - im.width) // 2, 35))
        draw = ImageDraw.Draw(canvas)
        draw.text((16, 10), p.stem, fill="black")
        thumbs.append(canvas)
    sheet = Image.new("RGB", (1840, 1340), "#20242b")
    for i, im in enumerate(thumbs):
        sheet.paste(im, ((i % 2) * 920, (i // 2) * 670))
    path = OUT / "radar_all_four.png"
    sheet.save(path, quality=90)
    return path



def telegram_api(method: str, data: dict, files: dict | None = None) -> dict:
    """Telegram Bot API helper with explicit error reporting."""
    if not TOKEN:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN topilmadi: workflow (.yml) ichida env bo'limiga "
            "TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }} qo'shing"
        )
    if not CHAT:
        raise RuntimeError("CHAT bo'sh: workflow env ichida CHAT ko'rsating")
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    response = requests.post(url, data=data, files=files, timeout=180)
    try:
        payload = response.json()
    except Exception as exc:
        raise RuntimeError(f"Telegram javobi JSON emas: HTTP {response.status_code}") from exc
    if not response.ok or not payload.get("ok"):
        raise RuntimeError(
            f"Telegram {method} xatosi: {payload.get('description', response.status_code)}"
        )
    return payload


def telegram_send_message(text: str) -> None:
    telegram_api("sendMessage", {
        "chat_id": CHAT,
        "text": text,
        "disable_web_page_preview": "true",
    })


def telegram_send_photo(photo: Path, caption: str) -> None:
    with photo.open("rb") as f:
        telegram_api("sendPhoto", {"chat_id": CHAT, "caption": caption}, {"photo": f})


def telegram_send_animation(animation: Path, caption: str) -> None:
    with animation.open("rb") as f:
        telegram_api(
            "sendAnimation",
            {"chat_id": CHAT, "caption": caption},
            {"animation": f},
        )


def build_status_message(now: datetime, geo: dict, shots: list[Path], failed: list[str] | None = None) -> str:
    stamp = now.strftime("%d.%m.%Y")
    clock = now.strftime("%H:%M")
    return (
        "📡 RADAR MONITORING\n"
        f"📅 Sana: {stamp}\n"
        f"🕒 Kuzatuv vaqti: {clock}\n"
        "⏱ Yangilanish: har 20 daqiqada\n"
        "🛰 Radarlar: Bekobod, Urganch, Buxoro, Namangan\n"
        f"🖼 Olingan radar tasvirlari: {len(shots)} ta\n"
        + (f"❗ Olinmadi: {', '.join(failed)}\n" if failed else "") +
        f"🗺 Tumanlar bazasi: {geo['features']} ta hududiy obyekt tekshirildi\n\n"
        "⚠️ Eslatma: hozirgi kod radar sahifalarining tasvirlarini oladi. "
        "Radar kadrlarining vaqt qatori va geografik koordinata/proyeksiyasi "
        "aniqlanmagani sababli tumanlar bo‘yicha yog‘in aks-sadosi xulosasi "
        "hamda oxirgi 60 daqiqalik haqiqiy radar animatsiyasi hali hisoblanmaydi.\n\n"
        "Manba: radar.meteo.uz"
    )


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    geo = inspect_geojson()
    log(f"GeoJSON: {geo['features']} features, {geo['named']} nomlangan")

    shots, failed = capture_all()
    combined = make_contact_sheet(shots)
    now_dt = datetime.now(TZ)
    message = build_status_message(now_dt, geo, shots, failed)

    # Text is always sent. The overview image is sent as a separate Telegram photo.
    telegram_send_message(message)
    log("Telegramga matnli radar hisoboti yuborildi.")

    # If a verified radar animation is later generated by the frame processor,
    # send it as an animation. Never relabel a collage of different radars as animation.
    animation = OUT / "radar_60min.gif"
    if animation.exists() and animation.stat().st_size > 0:
        telegram_send_animation(animation, "🎞 Oxirgi 60 daqiqalik radar animatsiyasi")
        log("Telegramga radar animatsiyasi yuborildi.")
    else:
        telegram_send_photo(
            combined,
            f"📡 Radarlarning joriy ko‘rinishi — {now_dt.strftime('%d.%m.%Y %H:%M')}",
        )
        log("Telegramga umumiy radar tasviri yuborildi (animatsiya fayli mavjud emas).")

    report = {
        "checked_at_tashkent": now_dt.isoformat(timespec="seconds"),
        "source": SITE,
        "radars_captured": len(shots),
        "radars_failed": failed,
        "combined_image": combined.name,
        "geojson": geo,
        "telegram": {
            "message_sent": True,
            "animation_sent": (OUT / "radar_60min.gif").exists(),
            "photo_sent": not (OUT / "radar_60min.gif").exists(),
        },
        "limitations": [
            "Haqiqiy 60 daqiqalik animatsiya uchun radar time-frame endpointi aniqlanishi kerak.",
            "Tuman kesimidagi aniqlash uchun radar raster koordinata/proyeksiya metama'lumoti kerak.",
            "Ushbu versiya tumanlar bo‘yicha yog‘in mavjudligini aniqlamaydi."
        ]
    }
    (OUT / "run_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "error.txt").write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
        log(f"ERROR: {type(exc).__name__}: {exc}")
        raise
