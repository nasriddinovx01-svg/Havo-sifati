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
CHAT = os.getenv("CHAT_ID", os.getenv("CHAT", "")).strip()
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


def choose_radar(page, name: str) -> None:
    """Select a radar using visible UI; supports native and custom dropdowns."""
    # If a native <select> exists, select by visible option.
    for i in range(page.locator("select").count()):
        sel = page.locator("select").nth(i)
        try:
            opts = sel.locator("option").all_text_contents()
            match = next((o.strip() for o in opts if o.strip() == name), None)
            if match:
                sel.select_option(label=match)
                return
        except Exception:
            pass

    # The website UI in user's screenshots has a custom "Radar" dropdown.
    # Try clicking the currently selected radar value (or the field labelled Radar).
    current = page.get_by_text(re.compile(r"^(Bekobod|Urganch|Buxoro \(Vaisala\)|Namangan \(Vaisala\))$"), exact=True)
    try:
        if current.count():
            current.first.click(timeout=2500)
        else:
            page.get_by_text("Radar", exact=True).last.click(timeout=2500)
        page.wait_for_timeout(700)
        page.get_by_text(name, exact=True).last.click(timeout=3500)
        return
    except Exception as e:
        raise RuntimeError(f"{name}: radar dropdownini tanlash muvaffaqiyatsiz: {e}") from e


def collect_network_log(page, path: Path) -> None:
    # Browser requests are captured by the event handler in main().
    path.write_text(json.dumps(NETWORK_EVENTS[-500:], ensure_ascii=False, indent=2), encoding="utf-8")


NETWORK_EVENTS: list[dict] = []


def capture_all() -> list[Path]:
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(TZ).strftime("%Y%m%d_%H%M")
    shots: list[Path] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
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

        for radar in RADARS:
            choose_radar(page, radar)
            page.wait_for_timeout(WAIT_MS)
            out = OUT / f"{stamp}_{re.sub(r'[^a-z0-9]+','_',radar.lower()).strip('_')}.png"
            page.screenshot(path=str(out), full_page=True)
            shots.append(out)
            log(f"Captured: {radar} -> {out.name}")

        browser.close()

    collect_network_log(None, OUT / "network_requests.json")
    return shots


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
    if not TOKEN or not CHAT:
        raise RuntimeError(
            "GitHub Secrets ichida TELEGRAM_BOT_TOKEN va CHAT_ID ko‘rsatilmagan"
        )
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


def build_status_message(now: datetime, geo: dict, shots: list[Path]) -> str:
    stamp = now.strftime("%d.%m.%Y")
    clock = now.strftime("%H:%M")
    return (
        "📡 RADAR MONITORING\n"
        f"📅 Sana: {stamp}\n"
        f"🕒 Kuzatuv vaqti: {clock}\n"
        "⏱ Yangilanish: har 20 daqiqada\n"
        "🛰 Radarlar: Bekobod, Urganch, Buxoro, Namangan\n"
        f"🖼 Olingan radar tasvirlari: {len(shots)} ta\n"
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

    shots = capture_all()
    combined = make_contact_sheet(shots)
    now_dt = datetime.now(TZ)
    message = build_status_message(now_dt, geo, shots)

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
