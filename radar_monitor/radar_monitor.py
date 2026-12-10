#!/usr/bin/env python3
"""Radar monitoring prototype for radar.meteo.uz. This first-stage runner inspects the live site and captures each radar view. It deliberately does NOT claim to produce a stitched 60-minute animation or district-level nowcast until the site's radar frame/API and geographic bounds have been verified. """
from __future__ import annotations
import json, os, re, sys, time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

SITE = "https://radar.meteo.uz"
RADARS = ["Bekobod", "Urganch", "Buxoro (Vaisala)", "Namangan (Vaisala)"]
OUT = Path(os.getenv("OUTPUT_DIR", "output"))
TZ = ZoneInfo("Asia/Tashkent")
WAIT_MS = int(os.getenv("PAGE_WAIT_MS", "18000"))
DRY_RUN = os.getenv("DRY_RUN", "true").lower() == "true"


def safe_name(s: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "_", s.lower()).strip("_")


def inspect_page(page):
    """Save DOM clues needed to implement robust radar/product/time selectors."""
    data = page.evaluate("""() => ({ title: document.title, url: location.href, selects: [...document.querySelectorAll('select')].map((e,i)=>({ i, value:e.value, text:e.innerText, outer:e.outerHTML.slice(0,1200) })), ranges: [...document.querySelectorAll('input[type=range]')].map((e,i)=>({ i, id:e.id, min:e.min, max:e.max, value:e.value, parent:(e.parentElement?.innerText||'').slice(0,160) })), buttons: [...document.querySelectorAll('button,[role=button]')].map((e,i)=>({ i, text:(e.innerText||e.getAttribute('aria-label')||'').trim().slice(0,100), aria:e.getAttribute('aria-label') })).filter(x=>x.text).slice(0,100), canvases: [...document.querySelectorAll('canvas')].map((e,i)=>({ i, width:e.width, height:e.height, cls:e.className })) })""")
    (OUT / "site_inspection.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def click_radar(page, name: str):
    """Try common accessible UI patterns; fail safely if the site changes."""
    # Native select path
    selects = page.locator("select")
    for i in range(selects.count()):
        sel = selects.nth(i)
        try:
            options = sel.locator("option").all_text_contents()
            match = next((x for x in options if x.strip() == name), None)
            if match:
                sel.select_option(label=match)
                return
        except Exception:
            pass

    # Custom dropdown path shown in the supplied screenshot.
    # Open the control whose nearby text identifies it as the Radar field.
    candidates = page.get_by_text("Radar", exact=True)
    for i in range(candidates.count()):
        try:
            candidates.nth(i).click(timeout=1200)
            page.get_by_text(name, exact=True).last.click(timeout=2500)
            return
        except Exception:
            continue

    # Last-resort exact visible option if dropdown is already open.
    try:
        page.get_by_text(name, exact=True).last.click(timeout=2000)
        return
    except Exception as exc:
        raise RuntimeError(
            f"{name} radarini UI orqali tanlab bo'lmadi. "
            "site_inspection.json va debug.png fayllarini tekshiring."
        ) from exc


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(TZ).strftime("%Y%m%d_%H%M")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(
            viewport={"width": 1600, "height": 1000},
            device_scale_factor=1,
            timezone_id="Asia/Tashkent"
        )
        page.goto(SITE, wait_until="domcontentloaded", timeout=120000)
        page.wait_for_timeout(WAIT_MS)
        inspect_page(page)
        page.screenshot(path=str(OUT / "debug_initial.png"), full_page=True)

        results = []
        for radar in RADARS:
            try:
                click_radar(page, radar)
                page.wait_for_timeout(WAIT_MS)
                path = OUT / f"{stamp}_{safe_name(radar)}.png"
                page.screenshot(path=str(path), full_page=True)
                results.append({"radar": radar, "screenshot": str(path), "status": "captured"})
                print(f"[OK] {radar}: {path}")
            except Exception as e:
                results.append({"radar": radar, "status": "failed", "error": str(e)})
                print(f"[X] {radar}: {e}", file=sys.stderr)
                page.screenshot(path=str(OUT / f"debug_{safe_name(radar)}.png"), full_page=True)

        browser.close()

    report = {
        "checked_at_tashkent": datetime.now(TZ).isoformat(timespec="seconds"),
        "site": SITE,
        "stage": "UI capture prototype; animation/nowcast not yet enabled",
        "results": results,
    }
    (OUT / "run_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if not any(x["status"] == "captured" for x in results):
        raise SystemExit("Hech bir radar skrinshoti olinmadi; output/site_inspection.json ni yuboring.")
    print("Tayyor. Bu bosqich hali Telegramga xabar yubormaydi.")


if __name__ == "__main__":
    main()
