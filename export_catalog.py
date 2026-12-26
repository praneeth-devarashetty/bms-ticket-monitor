"""Export BookMyShow city theatres and their physical screens (with venue_code IDs) to JSON."""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import datetime

from playwright.sync_api import sync_playwright

from bms_parser import (
    _parse_theatres_from_html,
    classify_screen_tier,
    parse_bms_response,
)
from db import IST

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")


def _base_screen(raw: str) -> str:
    m = re.match(r"^(.+?)\s*\([^)]+\)\s*$", (raw or "").strip())
    return m.group(1).strip() if m else (raw or "").strip()


def _save_outputs(
    city: str,
    theatres: list[dict],
    screens_map: dict[str, list[dict[str, str]]],
) -> None:
    screens_path = os.path.join(DATA_DIR, "theatre_screens.json")
    with open(screens_path, "w", encoding="utf-8") as f:
        json.dump(screens_map, f, indent=2)

    combined = [
        {
            "venue_code": t["venue_code"],
            "name": t["name"],
            "slug": t["slug"],
            "url": t["url"],
            "screens": screens_map.get(t["venue_code"], []),
        }
        for t in theatres
    ]
    combined_path = os.path.join(DATA_DIR, f"{city}_theatres_and_screens.json")
    with open(combined_path, "w", encoding="utf-8") as f:
        json.dump(combined, f, indent=2)


def main() -> None:
    parser = argparse.ArgumentParser(description="Export BMS theatres & screens with IDs")
    parser.add_argument("--city", default="hyderabad", help="City slug (default: hyderabad)")
    parser.add_argument("--cdp", default="", help="Optional Chrome CDP URL (e.g. http://127.0.0.1:9222)")
    parser.add_argument("--limit", type=int, default=0, help="Max theatres to fetch screens for (0 = all)")
    parser.add_argument("--theatres-only", action="store_true", help="Only fetch theatres list")
    args = parser.parse_args()

    os.makedirs(DATA_DIR, exist_ok=True)
    city = args.city.strip().lower()
    cinemas_url = f"https://in.bookmyshow.com/{city}/cinemas"
    theatres_path = os.path.join(DATA_DIR, "theatres.json")
    screens_path = os.path.join(DATA_DIR, "theatre_screens.json")

    with sync_playwright() as p:
        owns_browser = not bool(args.cdp.strip())
        if args.cdp.strip():
            browser = p.chromium.connect_over_cdp(args.cdp.strip())
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        else:
            browser = p.chromium.launch(
                headless=True,
                channel="chrome",
                args=["--disable-blink-features=AutomationControlled"],
            )
            ctx = browser.new_context(locale="en-IN", timezone_id="Asia/Kolkata")

        page = ctx.new_page()
        try:
            print(f"[1/2] Fetching theatres for '{city}'...")
            page.goto(cinemas_url, wait_until="domcontentloaded", timeout=25000)
            try:
                page.wait_for_selector('a[href*="/cinemas/"]', timeout=5000)
            except Exception:
                pass
            page.wait_for_timeout(1200)
            theatres = sorted(
                _parse_theatres_from_html(page.content(), city).values(),
                key=lambda x: x["name"],
            )
            print(f"  -> Found {len(theatres)} theatres.")

            existing_theatres = {}
            if os.path.isfile(theatres_path):
                try:
                    existing_theatres = json.load(open(theatres_path, encoding="utf-8-sig"))
                except Exception:
                    pass
            existing_theatres[city] = theatres
            with open(theatres_path, "w", encoding="utf-8") as f:
                json.dump(existing_theatres, f, indent=2)

            if args.theatres_only:
                print(f"Saved {theatres_path}")
                return

            screens_map: dict[str, list[dict[str, str]]] = {}
            if os.path.isfile(screens_path):
                try:
                    screens_map = json.load(open(screens_path, encoding="utf-8-sig"))
                except Exception:
                    pass

            today_compact = datetime.now(IST).strftime("%Y%m%d")
            targets = theatres[: args.limit] if args.limit > 0 else theatres
            print(f"[2/2] Fetching screens for {len(targets)} theatres (reusing single tab)...")

            for idx, t in enumerate(targets, 1):
                v_code = t["venue_code"]
                t_url = f"{t['url'].rstrip('/')}/{today_compact}"
                try:
                    page.goto(t_url, wait_until="domcontentloaded", timeout=20000)
                    try:
                        page.wait_for_function(
                            "() => Boolean(window.__INITIAL_STATE__ && window.__INITIAL_STATE__.venueShowtimesFunctionalApi)",
                            timeout=4500,
                        )
                    except Exception:
                        pass
                    content = page.content()
                    if "Attention Required! | Cloudflare" in content or "Sorry, you have been blocked" in content:
                        print(f"  [{idx}/{len(targets)}] {v_code} | {t['name']} -> BLOCKED")
                        continue
                    if "__INITIAL_STATE__" not in content:
                        state_json = page.evaluate(
                            "() => window.__INITIAL_STATE__ ? JSON.stringify(window.__INITIAL_STATE__) : ''"
                        )
                        if state_json:
                            content += f"\n<script>window.__INITIAL_STATE__ = {state_json};</script>"

                    res = parse_bms_response("text/html", content, t_url, "cinema")
                    merged: dict[str, str] = {
                        s["screen_name"]: s["tier"] for s in screens_map.get(v_code, [])
                    }
                    for s in res.showtimes:
                        if not s.screen:
                            continue
                        sname = _base_screen(s.screen)
                        tier = classify_screen_tier(s.screen, s.theatre)
                        if merged.get(sname) != "Premium":
                            merged[sname] = tier
                    if merged:
                        screens_map[v_code] = [
                            {"screen_name": k, "tier": v} for k, v in sorted(merged.items())
                        ]
                    print(f"  [{idx}/{len(targets)}] {v_code} | {t['name']} -> {len(screens_map.get(v_code, []))} screens")
                except Exception as exc:
                    print(f"  [{idx}/{len(targets)}] {v_code} | {t['name']} -> SKIP ({exc})")

                if idx % 5 == 0:
                    _save_outputs(city, theatres, screens_map)
                time.sleep(0.4)

            _save_outputs(city, theatres, screens_map)
            print(f"\nDone! Saved {theatres_path} and {screens_path}")
        finally:
            page.close()
            if owns_browser:
                browser.close()


if __name__ == "__main__":
    main()
