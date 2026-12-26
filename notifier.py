"""High-priority ntfy publisher and Android companion deep-link builder."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple


COMPANION_SCHEME = "bmsmonitor"
COMPANION_HOST = "open"


def build_companion_deep_link(
    seat_url: str = "",
    fallback_url: str = "",
    movie: str = "",
    theatre: str = "",
    time_ist: str = "",
) -> str:
    """Build a bmsmonitor://open?... URI handled by the Android companion APK."""
    params: Dict[str, str] = {}
    if seat_url:
        params["seat_url"] = seat_url
    if fallback_url:
        params["fallback_url"] = fallback_url
    if movie:
        params["movie"] = movie
    if theatre:
        params["theatre"] = theatre
    if time_ist:
        params["time"] = time_ist
    query = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
    return f"{COMPANION_SCHEME}://{COMPANION_HOST}?{query}"


def format_alert_message(
    alert_type: str,
    movie: str,
    theatre: str,
    screen: str,
    date: str,
    time_ist: str,
    seat_groups: Optional[List[List[str]]] = None,
) -> Tuple[str, str]:
    """Build concise, high-signal title and body for an ntfy alert."""
    prefix_map = {
        "showtime_opened": "SHOWTIME OPEN",
        "reopened": "REOPENED",
        "seats_available": "SEATS AVAILABLE",
        "test": "TEST ALERT",
    }
    prefix = prefix_map.get(alert_type, "TICKET ALERT")
    title = f"{prefix}: {movie}"

    lines = [
        f"Movie: {movie}",
        f"Theatre: {theatre}",
        f"Screen: {screen or 'Standard'}",
        f"Date: {date or 'Check listing'}",
        f"Time: {time_ist}",
    ]
    if seat_groups:
        if len(seat_groups) == 1 and len(seat_groups[0]) <= 4:
            grp = seat_groups[0]
            if len(grp) > 1:
                lines.append(f"Verified Seats: {', '.join(grp)} ({len(grp)} consecutive)")
            else:
                lines.append(f"Verified Seats: {grp[0]}")
        else:
            import re
            by_row: Dict[str, List[str]] = {}
            other: List[str] = []
            for grp in seat_groups:
                if not grp:
                    continue
                m1 = re.match(r"^([A-Z]+)(\d+)$", grp[0])
                m2 = re.match(r"^([A-Z]+)(\d+)$", grp[-1])
                if m1 and m2 and m1.group(1) == m2.group(1):
                    row = m1.group(1)
                    token = grp[0] if len(grp) == 1 else f"{row}{m1.group(2)}-{m2.group(2)}"
                    by_row.setdefault(row, []).append(token)
                else:
                    other.append(", ".join(grp))
            row_parts = [f"{r}: {', '.join(toks)}" for r, toks in by_row.items()]
            if other:
                row_parts.extend(other)
            lines.append(f"Verified Seats: {' | '.join(row_parts)}")

    return title, "\n".join(lines)


def send_ntfy_notification(
    ntfy_server: str,
    ntfy_topic: str,
    title: str,
    message: str,
    deep_link: str,
    priority: int = 5,
    ntfy_token: str = "",
    tags: Optional[List[str]] = None,
    timeout: int = 12,
) -> Tuple[bool, str]:
    """Send a high-priority Android notification via ntfy with an 'Open in BookMyShow' button."""
    server = (ntfy_server or "https://ntfy.sh").strip().rstrip("/")
    topic = (ntfy_topic or "").strip().strip("/")
    if not topic:
        return False, "ntfy topic is not configured in Settings"

    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "priority": max(1, min(5, int(priority or 5))),
        "tags": tags or ["ticket", "rotating_light"],
        "click": deep_link,
        "actions": [
            {
                "action": "view",
                "label": "Open in BookMyShow",
                "url": deep_link,
                "clear": True,
            }
        ],
    }

    body_bytes = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "BMS-Ticket-Monitor/1.0",
    }
    if ntfy_token:
        headers["Authorization"] = f"Bearer {ntfy_token.strip()}"

    req = urllib.request.Request(server, data=body_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if 200 <= status < 300:
                return True, ""
            return False, f"ntfy returned HTTP {status}"
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        return False, f"ntfy HTTP {e.code}: {detail or e.reason}"
    except urllib.error.URLError as e:
        return False, f"ntfy network error: {e.reason}"
    except TimeoutError:
        return False, f"ntfy timed out after {timeout}s"


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    title: str,
    message: str,
    booking_url: str = "",
    discussion_url: str = "",
    timeout: int = 12,
) -> Tuple[bool, str]:
    """Post an alert to a Telegram channel/chat via the Bot API (stdlib only)."""
    token = (bot_token or "").strip()
    target = (chat_id or "").strip()
    if not token:
        return False, "Telegram Bot Token is not configured in Settings"
    if not target:
        return False, "Telegram Channel @username or Chat ID is not configured in Settings"

    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if target.lower().startswith(prefix):
            target = target[len(prefix):].strip("/")
            break
    if not target.startswith("@") and not target.lstrip("-").isdigit():
        target = f"@{target}"

    text = f"{title}\n\n{message}".strip()
    if len(text) > 4000:
        text = text[:3997].rstrip() + "..."

    body: Dict[str, Any] = {
        "chat_id": target,
        "text": text,
        "disable_web_page_preview": True,
    }
    buttons: List[List[Dict[str, str]]] = []
    url = (booking_url or "").strip()
    if url.startswith(("http://", "https://")):
        buttons.append([{"text": "Open in BookMyShow", "url": url}])
    disc_url = (discussion_url or "").strip()
    if disc_url.startswith(("http://", "https://")):
        buttons.append([{"text": "💬 Discussion / Feedback", "url": disc_url}])
    if buttons:
        body["reply_markup"] = {"inline_keyboard": buttons}

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "BMS-Ticket-Monitor/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read().decode("utf-8", errors="replace")
            if 200 <= status < 300:
                return True, raw
            return False, f"Telegram returned HTTP {status}: {raw[:200]}"
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")[:250]
        except Exception:
            pass
        return False, f"Telegram HTTP {e.code}: {detail or e.reason}"
    except urllib.error.URLError as e:
        return False, f"Telegram network error: {e.reason}"
    except TimeoutError:
        return False, f"Telegram request timed out after {timeout}s"
