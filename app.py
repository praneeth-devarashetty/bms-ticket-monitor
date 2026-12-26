"""BookMyShow Ticket Monitor — local web dashboard, REST API, and background checker."""

from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import random
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from bms_parser import (
    CheckResult,
    SeatInfo,
    ShowtimeInfo,
    classify_screen_tier,
    fetch_city_catalog,
    fetch_html_playwright,
    fetch_seat_layout_playwright,
    fetch_url_content,
    find_matching_consecutive_seats,
    format_time_ist,
    matches_date_filter,
    matches_screen_filter,
    matches_showtime_filter,
    parse_bms_response,
    parse_bms_url,
    preview_seat_layout,
)
from db import Database, IST, now_ist_iso
from notifier import (
    build_companion_deep_link,
    format_alert_message,
    send_ntfy_notification,
    send_telegram_message,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
SCREENS_JSON_PATH = os.path.join(BASE_DIR, "data", "theatre_screens.json")
THEATRES_JSON_PATH = os.path.join(BASE_DIR, "data", "theatres.json")
_screens_json_mtime: float = 0.0
_theatres_json_mtime: float = 0.0


def sync_theatres_from_json_if_changed(db: Database) -> None:
    """Import data/theatres.json into SQLite catalog_theatres whenever the file changes."""
    global _theatres_json_mtime
    if not os.path.isfile(THEATRES_JSON_PATH):
        return
    try:
        mtime = os.path.getmtime(THEATRES_JSON_PATH)
        if mtime <= _theatres_json_mtime:
            return
        with open(THEATRES_JSON_PATH, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            for city, items in raw.items():
                if isinstance(items, list) and items:
                    db.save_city_catalog(str(city), [], items)
        _theatres_json_mtime = mtime
    except Exception:
        pass


def sync_screens_from_json_if_changed(db: Database) -> None:
    """Import data/theatre_screens.json into SQLite whenever the file is created or updated."""
    global _screens_json_mtime
    if not os.path.isfile(SCREENS_JSON_PATH):
        return
    try:
        mtime = os.path.getmtime(SCREENS_JSON_PATH)
        if mtime <= _screens_json_mtime:
            return
        with open(SCREENS_JSON_PATH, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return
        for v_code, items in raw.items():
            if not isinstance(items, list):
                continue
            normalized: List[Dict[str, str]] = []
            for item in items:
                if isinstance(item, str) and item.strip():
                    sname = item.strip()
                    normalized.append(
                        {"screen_name": sname, "tier": classify_screen_tier(sname)}
                    )
                elif isinstance(item, dict) and (item.get("screen_name") or "").strip():
                    sname = str(item["screen_name"]).strip()
                    tier = str(item.get("tier") or classify_screen_tier(sname)).strip()
                    normalized.append({"screen_name": sname, "tier": tier})
            if normalized:
                db.upsert_theatre_screens(str(v_code), normalized)
        _screens_json_mtime = mtime
    except Exception:
        pass


def _matches_theatre_filter(show: ShowtimeInfo, filter_theatres: str) -> bool:
    raw = (filter_theatres or "").strip()
    if not raw:
        return True
    sep = "|" if "|" in raw else ","
    tokens = [t.strip().lower() for t in raw.split(sep) if t.strip()]
    if not tokens:
        return True
    theatre_l = (show.theatre or "").lower()
    url_l = (show.seat_layout_url or "").lower()
    for tok in tokens:
        if tok in theatre_l or f"/{tok}/" in url_l:
            return True
    return False


def _build_date_urls(base_url: str, filter_date: str) -> List[str]:
    """Expand a BMS movie or buytickets URL across selected dates."""
    if "bookmyshow.com" not in base_url.lower():
        return [base_url]
    parsed_u = parse_bms_url(base_url)
    if parsed_u.url_type == "seat_layout":
        return [base_url]

    raw = (filter_date or "").strip()
    dates = [d.strip() for d in raw.split(",") if d.strip()]

    # If user gave a movie info URL (/movies/<city>/<slug>/ET...), convert to buytickets URL
    if "/buytickets/" not in base_url.lower():
        if parsed_u.url_type == "movie" and parsed_u.city and parsed_u.slug and parsed_u.event_code:
            bt_base = (
                f"https://in.bookmyshow.com/movies/{parsed_u.city}/"
                f"{parsed_u.slug}/buytickets/{parsed_u.event_code}"
            )
            if dates:
                return [f"{bt_base}/{d.replace('-', '')}" for d in dates]
            today_compact = datetime.now(IST).strftime("%Y%m%d")
            return [f"{bt_base}/{today_compact}"]
        return [base_url]

    if not dates:
        return [base_url]
    cleaned = re.sub(r"/\d{8}/?$", "", base_url.rstrip("/"))
    return [f"{cleaned}/{d.replace('-', '')}" for d in dates]


def _base_screen_name(raw_screen: str) -> str:
    """Strip per-movie format attributes in parentheses so each physical screen appears once."""
    s = (raw_screen or "").strip()
    m = re.match(r"^(.+?)\s*\([^)]+\)\s*$", s)
    return m.group(1).strip() if m else s


def _format_compact_seats(
    seat_groups: List[List[str]],
    all_seats: Optional[List[SeatInfo]] = None,
) -> str:
    """Format seat groups as compact ranges (C1-3) and summarize fully open rows."""
    full_rows: List[str] = []
    if all_seats:
        by_row: Dict[str, List[SeatInfo]] = {}
        for s in all_seats:
            by_row.setdefault(s.row, []).append(s)
        matched_rows = {
            re.match(r"^([A-Z]+)", grp[0]).group(1)
            for grp in seat_groups
            if grp and re.match(r"^([A-Z]+)", grp[0])
        }
        for r_name in sorted(matched_rows):
            r_seats = by_row.get(r_name, [])
            if len(r_seats) >= 2 and all(s.available for s in r_seats):
                full_rows.append(r_name)

    full_row_set = set(full_rows)
    ranges: List[str] = []
    for grp in seat_groups:
        if not grp:
            continue
        m_first = re.match(r"^([A-Z]+)(\d+)$", grp[0])
        m_last = re.match(r"^([A-Z]+)(\d+)$", grp[-1])
        if m_first and m_last and m_first.group(1) == m_last.group(1):
            row = m_first.group(1)
            if row in full_row_set:
                continue
            if len(grp) == 1:
                ranges.append(grp[0])
            else:
                ranges.append(f"{row}{m_first.group(2)}-{m_last.group(2)}")
        else:
            ranges.append(", ".join(grp))

    parts: List[str] = []
    if full_rows:
        parts.append(f"All seats open in rows {', '.join(full_rows)}")
    if ranges:
        shown = ", ".join(ranges[:6])
        if len(ranges) > 6:
            shown += f" (+{len(ranges) - 6} more)"
        parts.append(shown)
    return " | ".join(parts)


def _filter_seats_by_zone(seats: List[SeatInfo], row_zone: str) -> List[SeatInfo]:
    """Filter seats by row zone preset ('top_65', 'top_50', 'top_35', 'middle', 'all')."""
    zone = (row_zone or "top_50").strip().lower()
    if zone in {"all", "custom", ""}:
        return seats
    zoned: List[SeatInfo] = []
    for s in seats:
        cat = s.category or ""
        if not cat.startswith("zone:"):
            continue
        parts = cat.split(":")
        if len(parts) != 3:
            continue
        try:
            rank = int(parts[1])
            total = max(1, int(parts[2]))
        except ValueError:
            continue
        pct = rank / total  # 0.0 = farthest from screen, ~1.0 = closest to screen
        if zone == "top_35" and pct < 0.35:
            zoned.append(s)
        elif zone == "top_50" and pct < 0.50:
            zoned.append(s)
        elif zone == "top_65" and pct < 0.65:
            zoned.append(s)
        elif zone == "middle" and 0.30 <= pct <= 0.70:
            zoned.append(s)
    return zoned or seats


def _show_key(show: ShowtimeInfo) -> str:
    raw = f"{show.show_id}|{show.theatre}|{show.screen}|{show.date}|{show.time_ist}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


class MonitorEngine:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._locks_guard = threading.Lock()
        self._watch_locks: Dict[int, threading.Lock] = {}

    def _get_watch_lock(self, watch_id: int) -> threading.Lock:
        with self._locks_guard:
            if watch_id not in self._watch_locks:
                self._watch_locks[watch_id] = threading.Lock()
            return self._watch_locks[watch_id]

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="bms-monitor-loop", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def wake(self) -> None:
        self._wake_event.set()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.check_all_enabled()
            except Exception:
                pass
            settings = self.db.get_settings()
            try:
                interval = max(5, int(settings.get("poll_interval_seconds") or 60))
            except ValueError:
                interval = 60
            jittered = max(5.0, interval * random.uniform(0.9, 1.15))
            self._wake_event.wait(timeout=jittered)
            self._wake_event.clear()

    def check_all_enabled(self) -> List[Dict[str, Any]]:
        enabled = [w for w in self.db.list_watches() if w["enabled"]]
        if not enabled:
            return []
        if len(enabled) == 1:
            return [self.check_watch(enabled[0]["id"])]
        with ThreadPoolExecutor(max_workers=min(4, len(enabled))) as pool:
            return list(pool.map(lambda w: self.check_watch(w["id"]), enabled))

    def _dispatch_alert(
        self,
        watch_id: Optional[int],
        dedup_key: str,
        alert_type: str,
        movie: str,
        theatre: str,
        screen: str,
        date: str,
        time_ist: str,
        seat_url: str,
        fallback_url: str,
        seat_groups: Optional[List[List[str]]] = None,
    ) -> Optional[Dict[str, Any]]:
        if self.db.has_sent_alert(dedup_key):
            return None

        settings = self.db.get_settings()
        title, body = format_alert_message(
            alert_type=alert_type,
            movie=movie,
            theatre=theatre,
            screen=screen,
            date=date,
            time_ist=time_ist,
            seat_groups=seat_groups,
        )
        deep_link = build_companion_deep_link(
            seat_url=seat_url,
            fallback_url=fallback_url,
            movie=movie,
            theatre=theatre,
            time_ist=time_ist,
        )
        delivered, err = send_ntfy_notification(
            ntfy_server=settings.get("ntfy_server", "https://ntfy.sh"),
            ntfy_topic=settings.get("ntfy_topic", ""),
            title=title,
            message=body,
            deep_link=deep_link,
            priority=int(settings.get("ntfy_priority") or 5),
            ntfy_token=settings.get("ntfy_token", ""),
        )
        self._maybe_post_to_telegram(settings, title, body, seat_url or fallback_url)
        return self.db.record_alert(
            watch_id=watch_id,
            dedup_key=dedup_key,
            alert_type=alert_type,
            title=title,
            body=body,
            seat_url=seat_url,
            fallback_url=fallback_url,
            deep_link=deep_link,
            delivered=delivered,
            delivery_error=err,
        )

    def _dispatch_batch_alert(
        self,
        watch_id: Optional[int],
        items: List[Dict[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        if not items:
            return None
        if len(items) == 1:
            single = dict(items[0])
            single.pop("all_seats", None)
            return self._dispatch_alert(**single)

        first = items[0]
        settings = self.db.get_settings()
        movie = first["movie"]
        prefix_map = {
            "showtime_opened": "SHOWTIMES OPEN",
            "reopened": "REOPENED",
            "seats_available": "SEATS AVAILABLE",
        }
        summary_map = {
            "showtime_opened": f"{len(items)} new shows just opened for booking:",
            "reopened": f"{len(items)} shows just reopened (tickets available again):",
            "seats_available": f"Seats are now available for {len(items)} shows:",
        }
        summary_line = summary_map.get(
            first["alert_type"], f"{len(items)} shows have tickets available:"
        )
        prefix = prefix_map.get(first["alert_type"], "TICKET ALERTS")
        title = f"{prefix} ({len(items)}): {movie}"

        lines: List[str] = [
            f"Movie: {movie}",
            summary_line,
        ]
        for idx, it in enumerate(items[:12], 1):
            line = (
                f"{idx}. {it['theatre']} | Screen: {it['screen'] or 'Standard'} | "
                f"{it['date'] or 'Check'} {it['time_ist']}"
            )
            if it.get("seat_groups"):
                compact = _format_compact_seats(it["seat_groups"], it.get("all_seats"))
                if compact:
                    line += f" | Seats: {compact}"
            lines.append(line)
        if len(items) > 12:
            lines.append(f"...and {len(items) - 12} more show(s).")

        body = "\n".join(lines)
        deep_link = build_companion_deep_link(
            seat_url=first["seat_url"],
            fallback_url=first["fallback_url"],
            movie=movie,
            theatre=first["theatre"],
            time_ist=first["time_ist"],
        )
        delivered, err = send_ntfy_notification(
            ntfy_server=settings.get("ntfy_server", "https://ntfy.sh"),
            ntfy_topic=settings.get("ntfy_topic", ""),
            title=title,
            message=body,
            deep_link=deep_link,
            priority=int(settings.get("ntfy_priority") or 5),
            ntfy_token=settings.get("ntfy_token", ""),
        )
        self._maybe_post_to_telegram(settings, title, body, first["seat_url"] or first["fallback_url"])
        recorded = None
        for idx, it in enumerate(items):
            rec = self.db.record_alert(
                watch_id=watch_id,
                dedup_key=it["dedup_key"],
                alert_type=it["alert_type"],
                title=title if idx == 0 else f"{title} (#{idx + 1})",
                body=body,
                seat_url=it["seat_url"],
                fallback_url=it["fallback_url"],
                deep_link=deep_link,
                delivered=delivered,
                delivery_error=err,
            )
            if idx == 0:
                recorded = rec
        return recorded

    def check_watch(
        self, watch_id: int, override_result: Optional[CheckResult] = None
    ) -> Dict[str, Any]:
        with self._get_watch_lock(watch_id):
            watch = self.db.get_watch(watch_id)
            if not watch:
                return {"error": "Watch not found"}

            settings = self.db.get_settings()
            try:
                if override_result is not None:
                    result = override_result
                elif watch["url_type"] == "seat_layout" and "bookmyshow.com" in watch["url"].lower():
                    result = fetch_seat_layout_playwright(
                        watch["url"],
                        timeout=max(20, int(settings.get("request_timeout") or 15)),
                        user_agent=settings.get("user_agent", ""),
                        cdp_url=settings.get("cdp_url", ""),
                    )
                else:
                    target_urls = _build_date_urls(watch["url"], watch["filter_date"])
                    all_showtimes: List[ShowtimeInfo] = []
                    first_res: Optional[CheckResult] = None
                    for target_url in target_urls:
                        use_cdp_direct = (
                            bool((settings.get("cdp_url") or "").strip())
                            and not (settings.get("custom_cookie") or "").strip()
                            and "bookmyshow.com" in target_url.lower()
                        )
                        if use_cdp_direct:
                            ctype, text = fetch_html_playwright(
                                target_url,
                                timeout=max(20, int(settings.get("request_timeout") or 15)),
                                user_agent=settings.get("user_agent", ""),
                                cdp_url=settings.get("cdp_url", ""),
                            )
                        else:
                            try:
                                ctype, text = fetch_url_content(
                                    target_url,
                                    timeout=int(settings.get("request_timeout") or 15),
                                    user_agent=settings.get("user_agent", ""),
                                    custom_cookie=settings.get("custom_cookie", ""),
                                )
                            except RuntimeError as http_err:
                                if "403" in str(http_err) and "bookmyshow.com" in target_url.lower():
                                    ctype, text = fetch_html_playwright(
                                        target_url,
                                        timeout=max(20, int(settings.get("request_timeout") or 15)),
                                        user_agent=settings.get("user_agent", ""),
                                        cdp_url=settings.get("cdp_url", ""),
                                    )
                                else:
                                    raise
                        res_part = parse_bms_response(
                            ctype, text, target_url, watch["url_type"]
                        )
                        if first_res is None:
                            first_res = res_part
                        all_showtimes.extend(res_part.showtimes)
                    assert first_res is not None
                    result = CheckResult(
                        url=watch["url"],
                        url_type=watch["url_type"],
                        movie=first_res.movie,
                        theatre=first_res.theatre,
                        showtimes=all_showtimes,
                    )
            except Exception as exc:
                self.db.record_check_failure(watch_id, str(exc))
                return {
                    "watch": self.db.get_watch(watch_id),
                    "alerts_sent": [],
                    "error": str(exc),
                }

            prev_state = watch.get("last_state") or {}
            prev_shows: Dict[str, Dict[str, Any]] = dict(prev_state.get("shows") or {})
            next_shows: Dict[str, Dict[str, Any]] = dict(prev_shows)

            # Record discovered screens per theatre (movie-independent)
            screens_by_venue: Dict[str, List[Dict[str, str]]] = {}
            for show in result.showtimes:
                v_code = parse_bms_url(show.seat_layout_url).venue_code if show.seat_layout_url else ""
                if not v_code:
                    v_code = parse_bms_url(show.showtimes_url).venue_code if show.showtimes_url else ""
                if v_code and show.screen:
                    screens_by_venue.setdefault(v_code, []).append(
                        {
                            "screen_name": _base_screen_name(show.screen),
                            "tier": classify_screen_tier(show.screen, show.theatre),
                        }
                    )
            for v_code, sc_list in screens_by_venue.items():
                self.db.upsert_theatre_screens(v_code, sc_list)

            # When a movie watch targets specific theatre(s), BMS's movie URL only returns one format
            # (e.g. 2D) and omits separate format event codes (e.g. PCX / 3D / IMAX) and physical screens.
            # Enrich and merge matching-movie shows from the selected theatre(s)' cinema pages.
            if (
                override_result is None
                and watch["url_type"] == "movie"
                and (watch.get("filter_theatres") or "").strip()
            ):
                city_slug = parse_bms_url(watch["url"]).city.lower() or settings.get("default_city", "hyderabad")
                cat_theatres = self.db.get_city_catalog(city_slug).get("theatres", [])
                theatres_by_code = {t["venue_code"].upper(): t for t in cat_theatres}
                selected_parts = [
                    p.strip().lower()
                    for p in (watch.get("filter_theatres") or "").split("|")
                    if p.strip()
                ]
                selected_vcs = {
                    t["venue_code"].upper()
                    for t in cat_theatres
                    if any(part in (t.get("name") or "").lower() for part in selected_parts)
                }
                for s in result.showtimes:
                    if _matches_theatre_filter(s, watch.get("filter_theatres", "")):
                        vc = parse_bms_url(s.seat_layout_url).venue_code.upper() if s.seat_layout_url else ""
                        if vc and vc in theatres_by_code:
                            selected_vcs.add(vc)

                raw_dates = [d.strip() for d in (watch.get("filter_date") or "").split(",") if d.strip()]
                if not raw_dates:
                    raw_dates = [datetime.now(IST).strftime("%Y-%m-%d")]
                needed_pairs = sorted(
                    (vc, d.replace("-", ""))
                    for vc in selected_vcs
                    if vc in theatres_by_code
                    for d in raw_dates
                )

                def _norm_title(txt: str) -> str:
                    return re.sub(r"[^a-z0-9]+", "", (txt or "").lower())

                target_movie_norm = _norm_title(result.movie or watch.get("label", ""))
                existing_sids = {s.show_id for s in result.showtimes if s.show_id}
                sid_to_screen: Dict[str, str] = {}
                use_cdp_direct = bool((settings.get("cdp_url") or "").strip()) and not (settings.get("custom_cookie") or "").strip()
                for vc, d_compact in needed_pairs[:12]:
                    base_t_url = theatres_by_code[vc]["url"].rstrip("/")
                    c_url = f"{base_t_url}/{d_compact}" if d_compact else base_t_url
                    try:
                        if use_cdp_direct:
                            ct, ctext = fetch_html_playwright(
                                c_url,
                                timeout=max(20, int(settings.get("request_timeout") or 15)),
                                user_agent=settings.get("user_agent", ""),
                                cdp_url=settings.get("cdp_url", ""),
                            )
                        else:
                            try:
                                ct, ctext = fetch_url_content(
                                    c_url,
                                    timeout=int(settings.get("request_timeout") or 15),
                                    user_agent=settings.get("user_agent", ""),
                                    custom_cookie=settings.get("custom_cookie", ""),
                                )
                            except RuntimeError as http_err:
                                if "403" in str(http_err):
                                    ct, ctext = fetch_html_playwright(
                                        c_url,
                                        timeout=max(20, int(settings.get("request_timeout") or 15)),
                                        user_agent=settings.get("user_agent", ""),
                                        cdp_url=settings.get("cdp_url", ""),
                                    )
                                else:
                                    raise
                        cres = parse_bms_response(ct, ctext, c_url, "cinema")
                        for cs in cres.showtimes:
                            if cs.show_id and cs.screen:
                                sid_to_screen[cs.show_id] = cs.screen
                            if (
                                target_movie_norm
                                and cs.movie
                                and _norm_title(cs.movie) == target_movie_norm
                                and cs.show_id
                                and cs.show_id not in existing_sids
                            ):
                                if not cs.theatre:
                                    cs.theatre = theatres_by_code[vc]["name"]
                                result.showtimes.append(cs)
                                existing_sids.add(cs.show_id)
                    except Exception:
                        pass
                if sid_to_screen:
                    for s in result.showtimes:
                        if s.show_id in sid_to_screen:
                            s.screen = sid_to_screen[s.show_id]

            matched_shows: List[ShowtimeInfo] = []
            for show in result.showtimes:
                if not matches_date_filter(show.date, watch["filter_date"]):
                    continue
                if not _matches_theatre_filter(show, watch.get("filter_theatres", "")):
                    continue
                if not matches_screen_filter(show.screen, watch["filter_screen"]):
                    continue
                if not matches_showtime_filter(show.time_ist, watch["filter_showtime"]):
                    continue
                matched_shows.append(show)

            alerts_sent: List[Dict[str, Any]] = []
            pending_alerts: List[Dict[str, Any]] = []
            any_open = False
            any_sold_out = False
            any_seats_match = False

            watch_single_seat = bool(watch.get("watch_single_seat", False))
            effective_min_consec = 1 if watch_single_seat else max(1, int(watch["min_consecutive_seats"] or 1))
            has_seat_filter = bool(
                watch_single_seat
                or (watch["filter_rows"] or "").strip()
                or (watch["filter_seat_range"] or "").strip()
            )

            # Phase 1: Immediate showtime open/reopen alerts (don't wait for Playwright seat layouts)
            immediate_alerts: List[Dict[str, Any]] = []
            show_ctx: Dict[str, Dict[str, Any]] = {}
            watch_new_shows = bool(watch.get("watch_new_shows", True))
            watch_reopened = bool(watch.get("watch_reopened", True))

            for show in matched_shows:
                skey = _show_key(show)
                prev_entry = prev_shows.get(skey)
                prev_status = prev_entry.get("status") if prev_entry else None
                reopen_epoch = int(prev_entry.get("reopen_epoch", 0)) if prev_entry else 0
                seen_seat_sigs = set(prev_entry.get("seen_seat_sigs") or []) if prev_entry else set()
                prev_open_seats = set(prev_entry.get("open_seats") or []) if prev_entry else set()

                is_open = show.status in {"available", "fast_filling"}
                if show.status == "sold_out":
                    any_sold_out = True
                if is_open:
                    any_open = True

                seat_url = show.seat_layout_url
                fallback_url = show.showtimes_url or watch["url"]

                already_notified_seats = False
                if prev_status == "sold_out" and is_open:
                    reopen_epoch += 1
                    seen_seat_sigs = set()
                    if watch_reopened:
                        dedup_key = f"w{watch_id}:reopened:{skey}:e{reopen_epoch}"
                        if not self.db.has_sent_alert(dedup_key):
                            pre_groups = None
                            if show.seats:
                                target_pre = (
                                    _filter_seats_by_zone(show.seats, watch.get("row_zone", "top_50"))
                                    if (watch_single_seat and not (watch["filter_rows"] or "").strip())
                                    else show.seats
                                )
                                pre_groups = find_matching_consecutive_seats(
                                    target_pre,
                                    filter_rows=watch["filter_rows"],
                                    filter_seat_range=watch["filter_seat_range"],
                                    min_consecutive=effective_min_consec,
                                )
                                if pre_groups:
                                    already_notified_seats = True
                                    flat_sig = ",".join(s for grp in pre_groups for s in grp)
                                    seen_seat_sigs.add(hashlib.sha1(flat_sig.encode("utf-8")).hexdigest()[:12])
                            immediate_alerts.append(
                                {
                                    "watch_id": watch_id,
                                    "dedup_key": dedup_key,
                                    "alert_type": "reopened",
                                    "movie": show.movie,
                                    "theatre": show.theatre,
                                    "screen": show.screen,
                                    "date": show.date,
                                    "time_ist": show.time_ist,
                                    "seat_url": seat_url,
                                    "fallback_url": fallback_url,
                                    "seat_groups": pre_groups or None,
                                }
                            )
                elif is_open and prev_status not in {"available", "fast_filling"}:
                    if watch_new_shows:
                        dedup_key = f"w{watch_id}:showtime_opened:{skey}"
                        if not self.db.has_sent_alert(dedup_key):
                            pre_groups = None
                            if show.seats:
                                target_pre = (
                                    _filter_seats_by_zone(show.seats, watch.get("row_zone", "top_50"))
                                    if (watch_single_seat and not (watch["filter_rows"] or "").strip())
                                    else show.seats
                                )
                                pre_groups = find_matching_consecutive_seats(
                                    target_pre,
                                    filter_rows=watch["filter_rows"],
                                    filter_seat_range=watch["filter_seat_range"],
                                    min_consecutive=effective_min_consec,
                                )
                                if pre_groups:
                                    already_notified_seats = True
                                    flat_sig = ",".join(s for grp in pre_groups for s in grp)
                                    seen_seat_sigs.add(hashlib.sha1(flat_sig.encode("utf-8")).hexdigest()[:12])
                            immediate_alerts.append(
                                {
                                    "watch_id": watch_id,
                                    "dedup_key": dedup_key,
                                    "alert_type": "showtime_opened",
                                    "movie": show.movie,
                                    "theatre": show.theatre,
                                    "screen": show.screen,
                                    "date": show.date,
                                    "time_ist": show.time_ist,
                                    "seat_url": seat_url,
                                    "fallback_url": fallback_url,
                                    "seat_groups": pre_groups or None,
                                }
                            )

                show_ctx[skey] = {
                    "show": show,
                    "reopen_epoch": reopen_epoch,
                    "seen_seat_sigs": seen_seat_sigs,
                    "prev_open_seats": prev_open_seats,
                    "curr_open_seats": set() if show.status == "sold_out" else set(prev_open_seats),
                    "already_notified_with_seats": already_notified_seats,
                    "is_open": is_open,
                    "seat_url": seat_url,
                    "fallback_url": fallback_url,
                }

            if immediate_alerts:
                imm_rec = self._dispatch_batch_alert(watch_id, immediate_alerts)
                if imm_rec:
                    alerts_sent.append(imm_rec)

            # Phase 2: Parallel seat-layout checks, dispatching each show's seat alert as soon as ready
            def _process_show_seats(skey: str) -> None:
                ctx = show_ctx[skey]
                show = ctx["show"]
                if not show.seats:
                    return
                target_seats = show.seats
                if watch_single_seat and not (watch["filter_rows"] or "").strip():
                    target_seats = _filter_seats_by_zone(show.seats, watch.get("row_zone", "top_50"))

                seat_groups = find_matching_consecutive_seats(
                    target_seats,
                    filter_rows=watch["filter_rows"],
                    filter_seat_range=watch["filter_seat_range"],
                    min_consecutive=effective_min_consec,
                )
                ctx["seat_groups"] = seat_groups
                curr_seats = {s for grp in seat_groups for s in grp}
                ctx["curr_open_seats"] = curr_seats
                if not seat_groups:
                    return
                nonlocal any_seats_match
                any_seats_match = True
                flat_list = [s for grp in seat_groups for s in grp]
                newly_opened = curr_seats - ctx["prev_open_seats"]
                log_line = (
                    f"[{now_ist_iso()}] [SEAT-LOG] {show.movie} | {show.theatre} | "
                    f"{show.screen} | {show.date} {show.time_ist} | "
                    f"Seats({len(flat_list)}): {', '.join(flat_list[:30])}"
                    f"{' ...' if len(flat_list) > 30 else ''}"
                )
                print(log_line)
                try:
                    with open(os.path.join(BASE_DIR, "data", "seat_events.log"), "a", encoding="utf-8") as lf:
                        lf.write(log_line + "\n")
                except Exception:
                    pass

                if newly_opened and not ctx.get("already_notified_with_seats"):
                    # Show only the newly opened/cancelled seats (preserving contiguous runs)
                    new_groups: List[List[str]] = []
                    for grp in seat_groups:
                        run: List[str] = []
                        for s in grp:
                            if s in newly_opened:
                                run.append(s)
                            elif run:
                                new_groups.append(run)
                                run = []
                        if run:
                            new_groups.append(run)
                    new_sig = hashlib.sha1(",".join(sorted(newly_opened)).encode("utf-8")).hexdigest()[:12]
                    dedup_key = f"w{watch_id}:seats:{skey}:e{ctx['reopen_epoch']}:{int(time.time())}:{new_sig}"
                    alert = self._dispatch_alert(
                        watch_id=watch_id,
                        dedup_key=dedup_key,
                        alert_type="seats_available",
                        movie=show.movie,
                        theatre=show.theatre,
                        screen=show.screen,
                        date=show.date,
                        time_ist=show.time_ist,
                        seat_url=ctx["seat_url"],
                        fallback_url=ctx["fallback_url"],
                        seat_groups=new_groups or seat_groups,
                    )
                    if alert:
                        alerts_sent.append(alert)

            # Process shows that already carry seats (e.g. seat_layout watch or mock)
            for skey, ctx in show_ctx.items():
                if ctx["is_open"] and ctx["show"].seats:
                    _process_show_seats(skey)

            # Fetch remaining seat layouts in parallel and notify immediately as each completes
            pending_skeys = [
                skey
                for skey, ctx in show_ctx.items()
                if has_seat_filter
                and ctx["is_open"]
                and not ctx["show"].seats
                and ctx["seat_url"]
                and "bookmyshow.com" in ctx["seat_url"].lower()
            ]
            seat_errors: List[str] = []
            if pending_skeys:
                def _fetch_and_return(sk: str) -> str:
                    sh = show_ctx[sk]["show"]
                    for attempt in range(2):
                        try:
                            seat_res = fetch_seat_layout_playwright(
                                sh.seat_layout_url,
                                timeout=max(20, int(settings.get("request_timeout") or 15)),
                                user_agent=settings.get("user_agent", ""),
                                cdp_url=settings.get("cdp_url", ""),
                            )
                            if seat_res.showtimes and seat_res.showtimes[0].seats:
                                sh.seats = seat_res.showtimes[0].seats
                                break
                            if attempt == 0:
                                time.sleep(1.0)
                                continue
                            msg = f"{sh.time_ist}: 0 seats parsed from canvas"
                            seat_errors.append(msg)
                            print(f"[{now_ist_iso()}] [SEAT-EMPTY] {msg}")
                        except Exception as exc:
                            err_msg = f"{sh.time_ist}: {exc}"
                            seat_errors.append(err_msg)
                            print(f"[{now_ist_iso()}] [SEAT-ERR] {err_msg}")
                            break
                    return sk

                with ThreadPoolExecutor(max_workers=min(2, len(pending_skeys))) as pool:
                    futures = [pool.submit(_fetch_and_return, sk) for sk in pending_skeys]
                    for fut in as_completed(futures):
                        _process_show_seats(fut.result())

            for skey, ctx in show_ctx.items():
                show = ctx["show"]
                next_shows[skey] = {
                    "status": show.status,
                    "reopen_epoch": ctx["reopen_epoch"],
                    "seen_seat_sigs": sorted(ctx["seen_seat_sigs"]),
                    "open_seats": sorted(ctx["curr_open_seats"]),
                    "movie": show.movie,
                    "theatre": show.theatre,
                    "screen": show.screen,
                    "date": show.date,
                    "time_ist": show.time_ist,
                    "matching_seat_groups": ctx.get("seat_groups") or [],
                }

            if any_seats_match:
                status = "seats_available"
                detail = f"Matching seats available across {len(matched_shows)} show(s)"
            elif any_open:
                status = "open"
                detail = f"{len(matched_shows)} matching showtime(s) open"
                if seat_errors:
                    detail += f" (seat check note: {seat_errors[0]})"
            elif any_sold_out:
                status = "sold_out"
                detail = f"{len(matched_shows)} matching showtime(s) currently sold out"
            else:
                status = "watching"
                detail = (
                    "No matching showtimes open yet"
                    if not matched_shows
                    else f"Watching {len(matched_shows)} upcoming show(s)"
                )

            auto_label = ""
            if result.movie and result.theatre:
                auto_label = f"{result.movie} — {result.theatre}"
            elif result.movie:
                auto_label = result.movie
            elif result.theatre:
                auto_label = result.theatre

            self.db.record_check_success(
                watch_id=watch_id,
                status=status,
                status_detail=detail,
                state={"shows": next_shows},
                auto_label=auto_label,
            )
            return {
                "watch": self.db.get_watch(watch_id),
                "matched_showtimes": len(matched_shows),
                "alerts_sent": alerts_sent,
            }

    def _maybe_post_to_telegram(
        self, settings: Dict[str, str], title: str, body: str, target_url: str
    ) -> None:
        if (settings.get("telegram_enabled") or "").lower() != "true":
            return
        ok, info = send_telegram_message(
            bot_token=settings.get("telegram_bot_token", ""),
            chat_id=settings.get("telegram_chat_id", ""),
            title=title,
            message=body,
            booking_url=target_url,
            discussion_url=settings.get("telegram_discussion_url", ""),
        )
        if ok:
            print(f"[{now_ist_iso()}] [TELEGRAM] Posted alert to Telegram")
        else:
            print(f"[{now_ist_iso()}] [TELEGRAM] Failed: {info}")

    def send_test_telegram(self) -> Dict[str, Any]:
        settings = self.db.get_settings()
        title = "SHOWTIME DROP ALERTS (Test)"
        body = "Showtime Drop Alerts is live! Monitoring Hyderabad theatres & premium screens."
        ok, info = send_telegram_message(
            bot_token=settings.get("telegram_bot_token", ""),
            chat_id=settings.get("telegram_chat_id", ""),
            title=title,
            message=body,
            booking_url="https://in.bookmyshow.com",
            discussion_url=settings.get("telegram_discussion_url", ""),
        )
        return {"posted": ok, "detail": info, "title": title}

    def send_test_notification(self) -> Dict[str, Any]:
        settings = self.db.get_settings()
        seat_url = "https://in.bookmyshow.com/movies/HYD/seat-layout/ET00491771/PRHN/259279/20261216"
        fallback_url = "https://in.bookmyshow.com/buytickets/inox-gsm-mall-hyderabad/cinema-hyd-IGMH-MT/20261216"
        title, body = format_alert_message(
            alert_type="test",
            movie="BookMyShow Monitor Test",
            theatre="AMB Cinemas: Gachibowli, Hyderabad",
            screen="Screen 1 (Dolby Atmos)",
            date="2026-12-16",
            time_ist="07:30 PM IST",
            seat_groups=[["G8", "G9", "G10"]],
        )
        deep_link = build_companion_deep_link(
            seat_url=seat_url,
            fallback_url=fallback_url,
            movie="BookMyShow Monitor Test",
            theatre="AMB Cinemas: Gachibowli, Hyderabad",
            time_ist="07:30 PM IST",
        )
        delivered, err = send_ntfy_notification(
            ntfy_server=settings.get("ntfy_server", "https://ntfy.sh"),
            ntfy_topic=settings.get("ntfy_topic", ""),
            title=title,
            message=body,
            deep_link=deep_link,
            priority=int(settings.get("ntfy_priority") or 5),
            ntfy_token=settings.get("ntfy_token", ""),
            tags=["white_check_mark", "ticket"],
        )
        dedup_key = f"test:{int(time.time() * 1000)}"
        alert = self.db.record_alert(
            watch_id=None,
            dedup_key=dedup_key,
            alert_type="test",
            title=title,
            body=body,
            seat_url=seat_url,
            fallback_url=fallback_url,
            deep_link=deep_link,
            delivered=delivered,
            delivery_error=err,
        )
        return {
            "delivered": delivered,
            "error": err,
            "deep_link": deep_link,
            "alert": alert,
        }

    def simulate_opening(self, watch_id: int) -> Dict[str, Any]:
        watch = self.db.get_watch(watch_id)
        if not watch:
            return {"error": "Watch not found"}
        parsed = parse_bms_url(watch["url"])
        date = watch["filter_date"] or parsed.date or "2026-12-16"
        screen = (
            watch["filter_screen"].split(",")[0].strip()
            if watch["filter_screen"]
            else "IMAX 2D - Screen 1"
        )
        time_ist = "07:30 PM IST"
        if watch["filter_showtime"]:
            first = watch["filter_showtime"].split(",")[0].strip()
            if "-" in first:
                first = first.split("-", 1)[0].strip()
            time_ist = format_time_ist(first)

        row = "G"
        if watch["filter_rows"]:
            row = watch["filter_rows"].split(",")[0].split("-")[0].strip().upper() or "G"
        start_num = 8
        if watch["filter_seat_range"]:
            m = re.search(r"(\d+)", watch["filter_seat_range"])
            if m:
                start_num = int(m.group(1))
        count = max(2, int(watch["min_consecutive_seats"] or 1))
        seats = [
            SeatInfo(row=row, number=start_num + i, label=f"{row}{start_num + i}", available=True)
            for i in range(count)
        ]
        seat_url = (
            watch["url"]
            if watch["url_type"] == "seat_layout"
            else f"https://in.bookmyshow.com/movies/HYD/seat-layout/{parsed.event_code or 'ET00491771'}/{parsed.venue_code or 'PRHN'}/259279/{date.replace('-', '')}"
        )
        sim_result = CheckResult(
            url=watch["url"],
            url_type=watch["url_type"],
            movie=watch["label"] or "Simulated Opening Screening",
            theatre="AMB Cinemas: Gachibowli, Hyderabad",
            showtimes=[
                ShowtimeInfo(
                    show_id=f"sim-{watch_id}-{int(time.time())}",
                    movie=watch["label"] or "Simulated Opening Screening",
                    theatre="AMB Cinemas: Gachibowli, Hyderabad",
                    screen=screen,
                    date=date,
                    time_ist=time_ist,
                    status="available",
                    seat_layout_url=seat_url,
                    showtimes_url=watch["url"],
                    seats=seats,
                )
            ],
        )
        return self.check_watch(watch_id, override_result=sim_result)


def make_handler(db: Database, engine: MonitorEngine):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

        def _serve_static(self, rel_path: str) -> None:
            safe_path = os.path.normpath(rel_path).lstrip(os.sep)
            full_path = os.path.abspath(os.path.join(STATIC_DIR, safe_path))
            if not full_path.startswith(os.path.abspath(STATIC_DIR)) or not os.path.isfile(full_path):
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return
            mime, _ = mimetypes.guess_type(full_path)
            with open(full_path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path == "/" or path == "/index.html":
                self._serve_static("index.html")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return
            if path == "/api/state":
                sync_theatres_from_json_if_changed(db)
                sync_screens_from_json_if_changed(db)
                settings = db.get_settings()
                city = settings.get("default_city", "hyderabad")
                self._send_json(
                    {
                        "watches": db.list_watches(),
                        "settings": settings,
                        "alerts": db.list_alerts(limit=40),
                        "catalog": db.get_city_catalog(city),
                        "theatre_screens": db.get_theatre_screens(),
                        "server_time_ist": now_ist_iso(),
                    }
                )
                return
            if path == "/api/catalog":
                sync_theatres_from_json_if_changed(db)
                qs = urllib.parse.parse_qs(parsed.query)
                city = (qs.get("city") or [db.get_settings().get("default_city", "hyderabad")])[0]
                self._send_json(db.get_city_catalog(city))
                return
            if path == "/api/theatres/screens":
                sync_screens_from_json_if_changed(db)
                qs = urllib.parse.parse_qs(parsed.query)
                raw_codes = (qs.get("venue_codes") or [""])[0]
                codes = [c.strip() for c in raw_codes.split(",") if c.strip()] or None
                self._send_json({"theatre_screens": db.get_theatre_screens(codes)})
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON body"}, status=400)
                return

            if path == "/api/watches":
                url = (body.get("url") or "").strip()
                if not url:
                    self._send_json({"error": "BookMyShow URL is required"}, status=400)
                    return
                parsed_url = parse_bms_url(url)
                body["url_type"] = parsed_url.url_type
                if not body.get("filter_date") and parsed_url.date:
                    body["filter_date"] = parsed_url.date
                watch = db.create_watch(body)
                engine.wake()
                self._send_json({"watch": watch}, status=201)
                return

            if path == "/api/check-all":
                res = engine.check_all_enabled()
                self._send_json({"results": res})
                return

            if path == "/api/test-notification":
                res = engine.send_test_notification()
                status = 200 if res["delivered"] else 400
                self._send_json(res, status=status)
                return

            if path == "/api/test-telegram":
                res = engine.send_test_telegram()
                if not res["posted"]:
                    res["error"] = res.get("detail") or "Failed to post to Telegram"
                status = 200 if res["posted"] else 400
                self._send_json(res, status=status)
                return

            if path == "/api/catalog/sync":
                settings = db.get_settings()
                city = (body.get("city") or settings.get("default_city") or "hyderabad").strip().lower()
                try:
                    data = fetch_city_catalog(
                        city=city,
                        timeout=max(15, int(settings.get("request_timeout") or 15)),
                        user_agent=settings.get("user_agent", ""),
                        custom_cookie=settings.get("custom_cookie", ""),
                        cdp_url=settings.get("cdp_url", ""),
                    )
                    db.update_settings({"default_city": city})
                    saved = db.save_city_catalog(city, data["movies"], data["theatres"])
                    self._send_json({"catalog": saved, "warning": data.get("warning", "")})
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=502)
                return

            if path == "/api/catalog/movies":
                settings = db.get_settings()
                city = (body.get("city") or settings.get("default_city") or "hyderabad").strip().lower()
                title = (body.get("title") or "").strip()
                url = (body.get("url") or "").strip()
                if not title or not url:
                    self._send_json({"error": "Both movie name and BookMyShow URL are required"}, status=400)
                    return
                parsed_u = parse_bms_url(url)
                ev_code = parsed_u.event_code or f"MANUAL-{hashlib.sha1(url.encode('utf-8')).hexdigest()[:8].upper()}"
                slug = parsed_u.slug or re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "movie"
                catalog = db.add_catalog_movie(city=city, event_code=ev_code, title=title, slug=slug, url=url)
                self._send_json({"catalog": catalog}, status=201)
                return

            if path == "/api/theatres/screens/sync":
                settings = db.get_settings()
                city = (body.get("city") or settings.get("default_city") or "hyderabad").strip().lower()
                venue_codes = [str(c).strip().upper() for c in (body.get("venue_codes") or []) if str(c).strip()]
                catalog = db.get_city_catalog(city)
                theatres_map = {t["venue_code"].upper(): t for t in catalog.get("theatres", [])}
                errors: List[str] = []
                today_compact = datetime.now(IST).strftime("%Y%m%d")
                synced_total = 0
                for v_code in venue_codes[:10]:
                    t_info = theatres_map.get(v_code)
                    if not t_info:
                        continue
                    t_url = t_info["url"]
                    if "/buytickets/" in t_url.lower() and not re.search(r"/\d{8}/?$", t_url):
                        t_url = f"{t_url.rstrip('/')}/{today_compact}"
                    try:
                        try:
                            ctype, text = fetch_url_content(
                                t_url,
                                timeout=int(settings.get("request_timeout") or 15),
                                user_agent=settings.get("user_agent", ""),
                                custom_cookie=settings.get("custom_cookie", ""),
                            )
                        except RuntimeError as http_err:
                            if "403" in str(http_err):
                                ctype, text = fetch_html_playwright(
                                    t_url,
                                    timeout=max(20, int(settings.get("request_timeout") or 15)),
                                    user_agent="",
                                    cdp_url=settings.get("cdp_url", ""),
                                )
                            else:
                                raise
                        res = parse_bms_response(ctype, text, t_url, "cinema")
                        sc_list = [
                            {
                                "screen_name": _base_screen_name(s.screen),
                                "tier": classify_screen_tier(s.screen, s.theatre),
                            }
                            for s in res.showtimes
                            if s.screen
                        ]
                        if sc_list:
                            db.upsert_theatre_screens(v_code, sc_list)
                            synced_total += len({x["screen_name"] for x in sc_list})
                        else:
                            dbg_path = os.path.join(BASE_DIR, "data", f"debug_{v_code}.html")
                            with open(dbg_path, "w", encoding="utf-8", errors="replace") as df:
                                df.write(text)
                            errors.append(f"{v_code}: 0 screens parsed from {t_url}")
                    except Exception as exc:
                        errors.append(f"{v_code}: {exc}")
                self._send_json(
                    {
                        "theatre_screens": db.get_theatre_screens(venue_codes or None),
                        "synced_count": synced_total,
                        "errors": errors,
                    }
                )
                return

            if path == "/api/seat-preview":
                url = (body.get("url") or "").strip()
                if not url:
                    self._send_json({"error": "BookMyShow seat-layout URL is required"}, status=400)
                    return
                settings = db.get_settings()
                try:
                    preview = preview_seat_layout(
                        url=url,
                        timeout=max(20, int(settings.get("request_timeout") or 20)),
                        user_agent=settings.get("user_agent", ""),
                        custom_cookie=settings.get("custom_cookie", ""),
                        cdp_url=settings.get("cdp_url", ""),
                    )
                    self._send_json(preview)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                return

            m = re.match(r"^/api/watches/(\d+)/check$", path)
            if m:
                res = engine.check_watch(int(m.group(1)))
                self._send_json(res)
                return

            m = re.match(r"^/api/watches/(\d+)/simulate$", path)
            if m:
                res = engine.simulate_opening(int(m.group(1)))
                self._send_json(res)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

        def do_PUT(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                self._send_json({"error": "Invalid JSON body"}, status=400)
                return

            if path == "/api/settings":
                updated = db.update_settings(body)
                engine.wake()
                self._send_json({"settings": updated})
                return

            m = re.match(r"^/api/watches/(\d+)$", path)
            if m:
                if "url" in body and body["url"]:
                    body["url_type"] = parse_bms_url(body["url"]).url_type
                watch = db.update_watch(int(m.group(1)), body)
                if not watch:
                    self._send_json({"error": "Watch not found"}, status=404)
                    return
                self._send_json({"watch": watch})
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

        def do_DELETE(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            m = re.match(r"^/api/watches/(\d+)$", parsed.path)
            if m:
                ok = db.delete_watch(int(m.group(1)))
                self._send_json({"deleted": ok}, status=200 if ok else 404)
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    return Handler


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    db_path: str = "data/monitor.db",
    start_background: bool = True,
) -> Tuple[ThreadingHTTPServer, Database, MonitorEngine]:
    db = Database(db_path)
    sync_theatres_from_json_if_changed(db)
    sync_screens_from_json_if_changed(db)
    engine = MonitorEngine(db)
    if start_background:
        engine.start()
    httpd = ThreadingHTTPServer((host, port), make_handler(db, engine))
    return httpd, db, engine


def main() -> None:
    parser = argparse.ArgumentParser(description="BookMyShow Ticket Monitor")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port to listen on (default: 8765)")
    parser.add_argument(
        "--db",
        default=os.path.join(BASE_DIR, "data", "monitor.db"),
        help="Path to SQLite database file",
    )
    args = parser.parse_args()

    httpd, db, engine = create_server(host=args.host, port=args.port, db_path=args.db)
    print(f"BookMyShow Ticket Monitor running at http://{args.host}:{args.port}")
    print(f"SQLite database: {os.path.abspath(args.db)}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        engine.stop()
        httpd.server_close()
        db.close()


if __name__ == "__main__":
    main()
