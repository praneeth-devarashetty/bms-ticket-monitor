"""BookMyShow URL parser, listing/seat-layout fetcher, and filter engine."""

from __future__ import annotations

import gzip
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


@dataclass
class ParsedBmsUrl:
    url: str
    url_type: str  # 'movie' | 'cinema' | 'seat_layout'
    city: str = ""
    slug: str = ""
    event_code: str = ""
    venue_code: str = ""
    session_id: str = ""
    date: str = ""  # YYYY-MM-DD


@dataclass
class SeatInfo:
    row: str
    number: int
    label: str
    available: bool
    category: str = ""


@dataclass
class ShowtimeInfo:
    show_id: str
    movie: str
    theatre: str
    screen: str
    date: str  # YYYY-MM-DD
    time_ist: str  # e.g. '07:30 PM IST'
    status: str  # 'available' | 'fast_filling' | 'sold_out' | 'coming_soon'
    seat_layout_url: str = ""
    showtimes_url: str = ""
    seats: List[SeatInfo] = field(default_factory=list)


@dataclass
class CheckResult:
    url: str
    url_type: str
    movie: str = ""
    theatre: str = ""
    showtimes: List[ShowtimeInfo] = field(default_factory=list)


def normalize_date(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", raw)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return raw


def parse_bms_url(url: str) -> ParsedBmsUrl:
    """Parse BookMyShow movie, cinema, or seat-layout URLs."""
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    path = parsed.path.rstrip("/")

    # 1. Seat layout URL:
    # /movies/HYD/seat-layout/ET00491771/PRHN/259279/20261216
    m = re.search(
        r"/movies/([^/]+)/seat-?layout/([^/]+)/([^/]+)/([^/]+)(?:/(\d{8}))?",
        path,
        re.IGNORECASE,
    )
    if m:
        return ParsedBmsUrl(
            url=cleaned,
            url_type="seat_layout",
            city=m.group(1),
            event_code=m.group(2),
            venue_code=m.group(3),
            session_id=m.group(4),
            date=normalize_date(m.group(5) or ""),
        )

    # 2. Cinema buytickets URLs:
    # /cinemas/HYD/allu-cinemas-kokapet/buytickets/ALUC/20261124
    m = re.search(
        r"/cinemas/([^/]+)/([^/]+)/buytickets/([^/]+)(?:/(\d{8}))?",
        path,
        re.IGNORECASE,
    )
    if m:
        return ParsedBmsUrl(
            url=cleaned,
            url_type="cinema",
            city=m.group(1),
            slug=m.group(2),
            venue_code=m.group(3),
            date=normalize_date(m.group(4) or ""),
        )

    # /buytickets/inox-gsm-mall-hyderabad/cinema-aush-IGMH-MT/20261216
    m = re.search(
        r"/buytickets/([^/]+)/cinema-([^-]+)-([^-]+)-MT(?:/(\d{8}))?",
        path,
        re.IGNORECASE,
    )
    if m:
        return ParsedBmsUrl(
            url=cleaned,
            url_type="cinema",
            slug=m.group(1),
            city=m.group(2),
            venue_code=m.group(3),
            date=normalize_date(m.group(4) or ""),
        )

    # 3a. Modern Movie buytickets URL:
    # /movies/hyderabad/avengers-doomsday/buytickets/ET00526287/20261219
    m = re.search(
        r"/movies/([^/]+)/([^/]+)/buytickets/(ET\d+)(?:/(\d{8}))?",
        path,
        re.IGNORECASE,
    )
    if m:
        return ParsedBmsUrl(
            url=cleaned,
            url_type="movie",
            city=m.group(1),
            slug=m.group(2),
            event_code=m.group(3),
            date=normalize_date(m.group(4) or ""),
        )

    # 3b. Legacy Movie buytickets URL:
    # /buytickets/f2-hyderabad/movie-hyd-ET00073063-MT/20261216
    m = re.search(
        r"/buytickets/([^/]+)/movie-([^-]+)-([^-]+)-MT(?:/(\d{8}))?",
        path,
        re.IGNORECASE,
    )
    if m:
        return ParsedBmsUrl(
            url=cleaned,
            url_type="movie",
            slug=m.group(1),
            city=m.group(2),
            event_code=m.group(3),
            date=normalize_date(m.group(4) or ""),
        )

    # 4. Movie info URL:
    # /movies/hyderabad/movie-slug/ET00491771
    m = re.search(r"/movies/([^/]+)/([^/]+)/(ET\d+)", path, re.IGNORECASE)
    if m:
        return ParsedBmsUrl(
            url=cleaned,
            url_type="movie",
            city=m.group(1),
            slug=m.group(2),
            event_code=m.group(3),
        )

    # Fallback heuristic from path keywords
    lower = path.lower()
    if "seat-layout" in lower or "seatlayout" in lower:
        url_type = "seat_layout"
    elif "cinema" in lower or "venue" in lower:
        url_type = "cinema"
    else:
        url_type = "movie"
    return ParsedBmsUrl(url=cleaned, url_type=url_type)


def parse_time_to_minutes(raw: str) -> Optional[int]:
    """Parse '07:30 PM', '7:30 PM IST', '19:30', or ISO datetime to minutes since midnight."""
    s = (raw or "").strip().upper()
    s = re.sub(r"\s*IST$", "", s).strip()
    if not s:
        return None
    # ISO timestamp
    if "T" in s:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(IST)
            return dt.hour * 60 + dt.minute
        except ValueError:
            pass
    # 12-hour format
    m = re.match(r"^(\d{1,2}):(\d{2})\s*(AM|PM)$", s)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2))
        ampm = m.group(3)
        if hour == 12:
            hour = 0
        if ampm == "PM":
            hour += 12
        return hour * 60 + minute
    # 24-hour format
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour * 60 + minute
    return None


def format_time_ist(raw: str) -> str:
    """Format any time string cleanly as '07:30 PM IST'."""
    mins = parse_time_to_minutes(raw)
    if mins is None:
        s = (raw or "").strip()
        if s and not s.upper().endswith("IST"):
            return f"{s} IST"
        return s or "TBA IST"
    hour24, minute = divmod(mins, 60)
    ampm = "AM" if hour24 < 12 else "PM"
    hour12 = hour24 % 12
    if hour12 == 0:
        hour12 = 12
    return f"{hour12:02d}:{minute:02d} {ampm} IST"


def matches_date_filter(show_date: str, filter_date: str) -> bool:
    raw = (filter_date or "").strip()
    if not raw:
        return True
    targets = {normalize_date(part) for part in raw.split(",") if part.strip()}
    targets.discard("")
    if not targets:
        return True
    s = normalize_date(show_date)
    if not s:
        return False
    return s in targets


def matches_screen_filter(screen: str, filter_screen: str) -> bool:
    f = (filter_screen or "").strip()
    if not f:
        return True
    tokens = [t.strip().lower() for t in f.split(",") if t.strip()]
    screen_l = (screen or "").lower()
    return any(tok in screen_l for tok in tokens)


def matches_showtime_filter(time_ist: str, filter_showtime: str) -> bool:
    f = (filter_showtime or "").strip()
    if not f:
        return True
    show_mins = parse_time_to_minutes(time_ist)
    if show_mins is None:
        return f.lower() in time_ist.lower()

    for part in f.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            lo = parse_time_to_minutes(lo_s)
            hi = parse_time_to_minutes(hi_s)
            if lo is not None and hi is not None and lo <= show_mins <= hi:
                return True
        else:
            target = parse_time_to_minutes(part)
            if target is not None and target == show_mins:
                return True
    return False


def parse_row_filter(filter_rows: str) -> Optional[Set[str]]:
    f = (filter_rows or "").strip().upper()
    if not f:
        return None
    rows: Set[str] = set()
    for token in f.split(","):
        token = token.strip()
        if not token:
            continue
        m = re.match(r"^([A-Z])\s*-\s*([A-Z])$", token)
        if m:
            start, end = ord(m.group(1)), ord(m.group(2))
            if start > end:
                start, end = end, start
            for code in range(start, end + 1):
                rows.add(chr(code))
        else:
            rows.add(token)
    return rows or None


def parse_seat_range_filter(filter_seat_range: str) -> Optional[Set[int]]:
    f = (filter_seat_range or "").strip()
    if not f:
        return None
    nums: Set[int] = set()
    for token in f.split(","):
        token = token.strip()
        if not token:
            continue
        m = re.match(r"^(\d+)\s*(?:-|\.\.)\s*(\d+)$", token)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo > hi:
                lo, hi = hi, lo
            nums.update(range(lo, hi + 1))
        elif token.isdigit():
            nums.add(int(token))
    return nums or None


def parse_seat_label(label: str) -> Tuple[str, int]:
    m = re.match(r"^([A-Za-z]+)\s*-?\s*(\d+)$", label.strip())
    if m:
        return m.group(1).upper(), int(m.group(2))
    return "", 0


def find_matching_consecutive_seats(
    seats: List[SeatInfo],
    filter_rows: str = "",
    filter_seat_range: str = "",
    min_consecutive: int = 1,
) -> List[List[str]]:
    """Return lists of consecutive available seat labels matching row & seat range."""
    allowed_rows = parse_row_filter(filter_rows)
    allowed_nums = parse_seat_range_filter(filter_seat_range)
    min_consec = max(1, int(min_consecutive or 1))

    by_row: Dict[str, List[SeatInfo]] = {}
    for s in seats:
        if not s.available:
            continue
        row = s.row.upper()
        if allowed_rows is not None and row not in allowed_rows:
            continue
        if allowed_nums is not None and s.number not in allowed_nums:
            continue
        by_row.setdefault(row, []).append(s)

    groups: List[List[str]] = []
    for row in sorted(by_row.keys()):
        row_seats = sorted(by_row[row], key=lambda x: x.number)
        run: List[SeatInfo] = []
        for seat in row_seats:
            if not run or seat.number == run[-1].number + 1:
                run.append(seat)
            elif seat.number == run[-1].number:
                continue
            else:
                if len(run) >= min_consec:
                    groups.append([x.label for x in run])
                run = [seat]
        if len(run) >= min_consec:
            groups.append([x.label for x in run])
    return groups


def fetch_url_content(
    url: str,
    timeout: int = 15,
    user_agent: str = "",
    custom_cookie: str = "",
) -> Tuple[str, str]:
    """Fetch URL and return (content_type, decoded_text). Raises RuntimeError on failure."""
    headers = {
        "User-Agent": user_agent
        or (
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9",
        "Accept-Encoding": "gzip",
        "Cache-Control": "no-cache",
    }
    if custom_cookie:
        headers["Cookie"] = custom_cookie

    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status >= 400:
                raise RuntimeError(f"HTTP {status} fetching {url}")
            raw = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            content_type = resp.headers.get("Content-Type", "")
            text = raw.decode("utf-8", errors="replace")
            return content_type, text
    except urllib.error.HTTPError as e:
        if e.code == 403:
            raise RuntimeError(
                "HTTP 403 Forbidden (BookMyShow bot/Cloudflare check — "
                "update session Cookie in Settings if needed)"
            ) from e
        raise RuntimeError(f"HTTP {e.code}: {e.reason}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Network error: {e.reason}") from e
    except TimeoutError as e:
        raise RuntimeError(f"Timed out after {timeout}s") from e




def fetch_html_playwright(
    url: str,
    timeout: int = 25,
    user_agent: str = "",
    cdp_url: str = "",
) -> Tuple[str, str]:
    """Fallback HTML fetcher via Chrome Playwright when urllib hits Cloudflare HTTP 403."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "HTTP 403 Forbidden from BookMyShow and Playwright is not installed."
        ) from exc

    with sync_playwright() as p:
        owns_browser = not bool(cdp_url.strip())
        if cdp_url.strip():
            browser = p.chromium.connect_over_cdp(cdp_url.strip())
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        else:
            launch_args = ["--disable-blink-features=AutomationControlled"]
            browser = None
            for channel in ("chrome", "msedge", None):
                try:
                    kwargs: Dict[str, Any] = {"headless": True, "args": launch_args}
                    if channel:
                        kwargs["channel"] = channel
                    browser = p.chromium.launch(**kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                raise RuntimeError("Could not launch Chrome/Edge/Chromium via Playwright")
            ctx_kwargs: Dict[str, Any] = {
                "locale": "en-IN",
                "timezone_id": "Asia/Kolkata",
            }
            if user_agent:
                ctx_kwargs["user_agent"] = user_agent
            ctx = browser.new_context(**ctx_kwargs)

        pg = ctx.new_page()
        xhr_payloads: List[Any] = []

        def _on_resp(resp: Any) -> None:
            try:
                if "bookmyshow.com" in resp.url and "json" in (resp.headers.get("content-type") or "").lower():
                    data = resp.json()
                    if isinstance(data, dict):
                        xhr_payloads.append(data)
            except Exception:
                pass

        pg.on("response", _on_resp)
        try:
            if owns_browser:
                pg.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            pg.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            try:
                pg.wait_for_selector('a[href*="ET"], a[href*="/cinemas/"], [data-session-id]', timeout=6000)
            except Exception:
                pass
            pg.wait_for_timeout(2500)
            content = pg.content()
            if "__INITIAL_STATE__" not in content:
                state_json = pg.evaluate(
                    "() => window.__INITIAL_STATE__ ? JSON.stringify(window.__INITIAL_STATE__) : ''"
                )
                if state_json:
                    content += f"\n<script>window.__INITIAL_STATE__ = {state_json};</script>"
            if xhr_payloads:
                content += f"\n<script>window.__BMS_XHR_STATE__ = {json.dumps({'items': xhr_payloads})};</script>"
        finally:
            pg.close()
            if owns_browser:
                browser.close()
    if "Attention Required! | Cloudflare" in content or "Sorry, you have been blocked" in content:
        raise RuntimeError("Cloudflare blocked headless browser")
    return "text/html; charset=utf-8", content


def fetch_seat_layout_playwright(
    url: str,
    timeout: int = 25,
    user_agent: str = "",
    cdp_url: str = "",
) -> CheckResult:
    """Render a live BookMyShow seat-layout URL in Chrome via Playwright and read canvas seats."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is required for live BookMyShow seat-layout URLs. "
            "Run: py -m pip install playwright && py -m playwright install chromium"
        ) from exc

    parsed_u = parse_bms_url(url)
    ua = user_agent or (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    seats: List[SeatInfo] = []
    body_txt = ""

    with sync_playwright() as p:
        owns_browser = not bool(cdp_url.strip())
        if cdp_url.strip():
            browser = p.chromium.connect_over_cdp(cdp_url.strip())
            context = browser.contexts[0] if browser.contexts else browser.new_context()
        else:
            launch_args = ["--disable-blink-features=AutomationControlled"]
            browser = None
            for channel in ("chrome", "msedge", None):
                try:
                    kwargs: Dict[str, Any] = {"headless": True, "args": launch_args}
                    if channel:
                        kwargs["channel"] = channel
                    browser = p.chromium.launch(**kwargs)
                    break
                except Exception:
                    continue
            if browser is None:
                raise RuntimeError("Could not launch Chrome/Edge/Chromium via Playwright")
            context = browser.new_context(
                user_agent=ua,
                locale="en-IN",
                timezone_id="Asia/Kolkata",
                viewport={"width": 1280, "height": 900},
            )

        page = context.new_page()
        try:
            page.add_init_script(
                """
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                window.__bmsCanvasDraws = [];
                const origFT = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(t, x, y, ...rest) {
                    const m = this.getTransform();
                    window.__bmsCanvasDraws.push({
                        t: String(t),
                        x: Math.round(m.e + x),
                        y: Math.round(m.f + y),
                        fs: String(this.fillStyle).toLowerCase()
                    });
                    return origFT.call(this, t, x, y, ...rest);
                };
                """
            )
            page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            try:
                page.wait_for_function(
                    "() => window.__bmsCanvasDraws && window.__bmsCanvasDraws.length > 50",
                    timeout=12000,
                )
            except Exception:
                pass
            page.wait_for_timeout(800)
            # Dismiss "How many seats?" modal if present
            page.evaluate(
                """() => {
                    const b = [...document.querySelectorAll('button, [role=button], div[id*="proceed"], #proceed-Qty')].find(
                        x => /select seats|proceed/i.test(x.innerText || '') || x.id === 'proceed-Qty'
                    );
                    if (b) b.click();
                }"""
            )
            page.wait_for_timeout(1200)

            body_txt = page.evaluate("() => (document.body ? document.body.innerText : '').slice(0, 2000)")
            draws = page.evaluate("() => window.__bmsCanvasDraws || []")
        finally:
            page.close()
            if owns_browser:
                browser.close()

    if "Attention Required! | Cloudflare" in body_txt or "Sorry, you have been blocked" in body_txt:
        raise RuntimeError("Cloudflare blocked headless browser on seat-layout page")

    # Deduplicate redraws at the same coordinates
    unique_draws: Dict[Tuple[str, int, int, str], Dict[str, Any]] = {}
    for d in draws:
        key = (d["t"], int(d["x"]), int(d["y"]), d["fs"])
        unique_draws[key] = d
    items = list(unique_draws.values())

    # 1. Extract row labels (single/double uppercase letters on the left edge, x <= 45)
    row_labels: List[Tuple[str, int]] = []
    seen_row_y: Set[Tuple[str, int]] = set()
    for d in items:
        t = d["t"].strip()
        if d["x"] <= 45 and d["fs"] == "#000000" and re.match(r"^[A-Z]{1,2}$", t):
            ry = d["y"]
            if (t, ry) not in seen_row_y:
                seen_row_y.add((t, ry))
                row_labels.append((t, ry))
    row_labels.sort(key=lambda r: r[1])

    # Map each row to its 0-based index from the farthest/back row (0 = farthest from screen)
    row_rank_from_back: Dict[str, int] = {}
    total_rows = len(row_labels)
    if row_labels:
        screen_ys = [
            d["y"]
            for d in items
            if "all eyes" in d["t"].lower() or "screen this way" in d["t"].lower()
        ]
        median_y = row_labels[total_rows // 2][1]
        screen_at_top = bool(screen_ys and (sum(screen_ys) / len(screen_ys)) < median_y)
        ordered_from_back = list(reversed(row_labels)) if screen_at_top else list(row_labels)
        for idx, (r_name, _ry) in enumerate(ordered_from_back):
            row_rank_from_back[r_name] = idx

    # 2. Match seat digits to nearest row within +/- 15px vertically, then merge adjacent digits
    if row_labels:
        by_row_digits: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
        for d in items:
            t = d["t"].strip()
            if d["x"] > 45 and d["fs"] in ("#666666", "#ffffff") and re.match(r"^\d+$", t):
                # Find closest row label in y
                best_row = min(row_labels, key=lambda r: abs(r[1] - d["y"]))
                if abs(best_row[1] - d["y"]) <= 15:
                    by_row_digits.setdefault(best_row, []).append(d)

        seen_seats: Set[str] = set()
        for (row_name, _ry), digits in by_row_digits.items():
            # Sort left-to-right; merge digits within 14px horizontally of same color
            digits.sort(key=lambda item: item["x"])
            clusters: List[List[Dict[str, Any]]] = []
            for dg in digits:
                if (
                    clusters
                    and abs(dg["x"] - clusters[-1][-1]["x"]) <= 14
                    and dg["fs"] == clusters[-1][-1]["fs"]
                ):
                    clusters[-1].append(dg)
                else:
                    clusters.append([dg])

            for cl in clusters:
                num_str = "".join(c["t"].strip() for c in cl)
                if not num_str.isdigit():
                    continue
                num = int(num_str)
                if num <= 0:
                    continue
                label = f"{row_name}{num}"
                if label in seen_seats:
                    continue
                seen_seats.add(label)
                available = cl[0]["fs"] == "#666666"
                seats.append(
                    SeatInfo(
                        row=row_name,
                        number=num,
                        label=label,
                        available=available,
                        category=f"zone:{row_rank_from_back.get(row_name, 0)}:{total_rows}",
                    )
                )

    lines = [ln.strip() for ln in body_txt.splitlines() if ln.strip() and "Skip to main" not in ln]
    movie = lines[0] if len(lines) > 0 else (parsed_u.slug.replace("-", " ").title() or "BookMyShow Screening")
    theatre = lines[1] if len(lines) > 1 else (parsed_u.venue_code or "Theatre")
    time_m = re.search(r"\b(\d{1,2}:\d{2}\s*(?:AM|PM))\b", body_txt, re.IGNORECASE)
    time_ist = format_time_ist(time_m.group(1)) if time_m else "TBA IST"
    any_avail = any(s.available for s in seats)

    return CheckResult(
        url=url,
        url_type="seat_layout",
        movie=movie,
        theatre=theatre,
        showtimes=[
            ShowtimeInfo(
                show_id=parsed_u.session_id or url,
                movie=movie,
                theatre=theatre,
                screen=("PCX Screen" if "pcx" in body_txt.lower() else "Seat Layout"),
                date=parsed_u.date,
                time_ist=time_ist,
                status="available" if any_avail else ("sold_out" if seats else "watching"),
                seat_layout_url=url,
                showtimes_url=url,
                seats=seats,
            )
        ],
    )

def _normalize_status(raw_status: Any) -> str:
    s = str(raw_status or "").strip().lower()
    if s in {"sold_out", "soldout", "sold out", "housefull", "0", "unavailable", "closed"}:
        return "sold_out"
    if s in {"fast_filling", "fast filling", "almost_full", "2"}:
        return "fast_filling"
    if s in {"coming_soon", "upcoming", "not_open"}:
        return "coming_soon"
    return "available"


def _parse_seat_list(raw_seats: Any) -> List[SeatInfo]:
    seats: List[SeatInfo] = []
    if not isinstance(raw_seats, list):
        return seats
    for item in raw_seats:
        if isinstance(item, str):
            row, num = parse_seat_label(item)
            if row and num:
                seats.append(SeatInfo(row=row, number=num, label=f"{row}{num}", available=True))
        elif isinstance(item, dict):
            label = str(item.get("label") or item.get("seat") or "").strip()
            row = str(item.get("row") or "").strip().upper()
            num = int(item.get("number") or 0)
            if label and (not row or not num):
                row, num = parse_seat_label(label)
            if not label and row and num:
                label = f"{row}{num}"
            avail = item.get("available")
            if avail is None:
                st = str(item.get("status") or "available").lower()
                avail = st in {"available", "open", "1", "true", "free"}
            if row and num:
                seats.append(
                    SeatInfo(
                        row=row,
                        number=num,
                        label=label,
                        available=bool(avail),
                        category=str(item.get("category") or ""),
                    )
                )
    return seats



def _walk_bms_initial_state(
    node: Any,
    source_url: str,
    movie_default: str,
    city_default: str,
    ctx_venue_name: str = "",
    ctx_venue_code: str = "",
    ctx_event_code: str = "",
    out: Optional[List[ShowtimeInfo]] = None,
) -> List[ShowtimeInfo]:
    """Recursively extract showtimes from BookMyShow's modern __INITIAL_STATE__ JSON."""
    if out is None:
        out = []

    if isinstance(node, dict):
        add_data = node.get("additionalData") if isinstance(node.get("additionalData"), dict) else {}

        venue_name = (
            node.get("venueName")
            or add_data.get("venueName")
            or node.get("cinemaName")
            or ctx_venue_name
        )
        # Some venue cards store the theatre name in title/label alongside venueCode
        v_code = add_data.get("venueCode") or node.get("venueCode") or ctx_venue_code
        if not venue_name and v_code:
            for key in ("title", "label", "name"):
                val = node.get(key)
                if isinstance(val, str) and val.strip():
                    venue_name = val.strip()
                    break
        # Also check venue header components in modern BMS cards
        if not venue_name:
            for key in ("venueTitle", "header"):
                sub = node.get(key)
                if isinstance(sub, dict) and isinstance(sub.get("title"), str):
                    venue_name = sub["title"].strip()
                    break

        ev_code = add_data.get("eventCode") or node.get("eventCode") or ctx_event_code
        ev_name = (
            node.get("eventTitle")
            or add_data.get("eventTitle")
            or node.get("movieName")
            or movie_default
        )

        # Check if this dict contains a modern `showtimes` list
        st_list = node.get("showtimes")
        if isinstance(st_list, list) and st_list and isinstance(st_list[0], dict) and (
            "additionalData" in st_list[0] or "screenAttr" in st_list[0] or "title" in st_list[0]
        ):
            for idx, st in enumerate(st_list):
                if not isinstance(st, dict):
                    continue
                st_add = st.get("additionalData") if isinstance(st.get("additionalData"), dict) else {}
                sid = str(st_add.get("sessionId") or st.get("sessionId") or f"s{idx}")
                raw_time = str(st_add.get("showTime") or st.get("title") or "").strip()
                if not raw_time:
                    continue
                date_code = str(st_add.get("showDateCode") or "").strip()
                date_fmt = normalize_date(date_code)
                screen = str(
                    st.get("screenAttr")
                    or st_add.get("attributes")
                    or st_add.get("audi")
                    or "Standard"
                ).strip()
                avail = str(st_add.get("availStatus") or "").strip()
                style_id = str(st.get("styleId") or "").lower()
                cta = st.get("cta") if isinstance(st.get("cta"), dict) else {}
                cta_type = str(cta.get("type") or "").lower()

                if avail == "0" or cta_type == "toast" or "grey" in style_id:
                    status = "sold_out"
                elif avail == "2" or "orange" in style_id or "yellow" in style_id:
                    status = "fast_filling"
                else:
                    status = "available"

                seat_url = ""
                cta_add = cta.get("additionalData") if isinstance(cta.get("additionalData"), dict) else {}
                for url_key in ("url", "link", "redirectUrl"):
                    if isinstance(cta.get(url_key), str) and "seat" in cta[url_key]:
                        seat_url = cta[url_key]
                        break
                    if isinstance(cta_add.get(url_key), str) and "seat" in cta_add[url_key]:
                        seat_url = cta_add[url_key]
                        break
                if not seat_url and ev_code and v_code and sid and date_code:
                    city_seg = city_default or "HYD"
                    seat_url = f"https://in.bookmyshow.com/movies/{city_seg}/seat-layout/{ev_code}/{v_code}/{sid}/{date_code}"

                out.append(
                    ShowtimeInfo(
                        show_id=sid,
                        movie=html.unescape(str(ev_name or "BookMyShow Movie").strip()),
                        theatre=html.unescape(str(venue_name or v_code or "Theatre").strip()),
                        screen=html.unescape(screen),
                        date=date_fmt,
                        time_ist=format_time_ist(raw_time),
                        status=status,
                        seat_layout_url=seat_url,
                        showtimes_url=source_url,
                    )
                )

        for v in node.values():
            if isinstance(v, (dict, list)):
                _walk_bms_initial_state(
                    v,
                    source_url=source_url,
                    movie_default=ev_name,
                    city_default=city_default,
                    ctx_venue_name=venue_name,
                    ctx_venue_code=v_code,
                    ctx_event_code=ev_code,
                    out=out,
                )
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                _walk_bms_initial_state(
                    item,
                    source_url=source_url,
                    movie_default=movie_default,
                    city_default=city_default,
                    ctx_venue_name=ctx_venue_name,
                    ctx_venue_code=ctx_venue_code,
                    ctx_event_code=ctx_event_code,
                    out=out,
                )
    return out


def _parse_json_payload(data: Dict[str, Any], source_url: str, url_type: str) -> CheckResult:
    movie_default = str(data.get("movie") or data.get("eventName") or "").strip()
    theatre_default = str(data.get("theatre") or data.get("venueName") or "").strip()
    showtimes_url_default = str(data.get("showtimes_url") or source_url).strip()

    showtimes: List[ShowtimeInfo] = []

    # Format A: Normalized JSON (used by simulator and clean API adapters)
    if "showtimes" in data and isinstance(data["showtimes"], list):
        for idx, st in enumerate(data["showtimes"]):
            if not isinstance(st, dict):
                continue
            movie = str(st.get("movie") or movie_default or "Unknown Movie").strip()
            theatre = str(st.get("theatre") or theatre_default or "Unknown Theatre").strip()
            screen = str(st.get("screen") or st.get("audi") or "Standard").strip()
            date = normalize_date(str(st.get("date") or data.get("date") or ""))
            time_ist = format_time_ist(str(st.get("time_ist") or st.get("time") or ""))
            status = _normalize_status(st.get("status", "available"))
            show_id = str(
                st.get("show_id")
                or st.get("session_id")
                or f"{theatre}|{screen}|{date}|{time_ist}|{idx}"
            )
            seat_url = str(st.get("seat_layout_url") or st.get("seat_url") or "").strip()
            fallback_url = str(st.get("showtimes_url") or showtimes_url_default).strip()
            seats = _parse_seat_list(st.get("seats") or [])
            showtimes.append(
                ShowtimeInfo(
                    show_id=show_id,
                    movie=movie,
                    theatre=theatre,
                    screen=screen,
                    date=date,
                    time_ist=time_ist,
                    status=status,
                    seat_layout_url=seat_url,
                    showtimes_url=fallback_url,
                    seats=seats,
                )
            )
    # Format B: Direct seat-layout JSON object
    elif "seats" in data and isinstance(data["seats"], list):
        seats = _parse_seat_list(data["seats"])
        any_avail = any(s.available for s in seats)
        status = _normalize_status(
            data.get("status") or ("available" if any_avail else "sold_out")
        )
        showtimes.append(
            ShowtimeInfo(
                show_id=str(data.get("show_id") or data.get("session_id") or source_url),
                movie=movie_default or "Unknown Movie",
                theatre=theatre_default or "Unknown Theatre",
                screen=str(data.get("screen") or data.get("audi") or "Standard").strip(),
                date=normalize_date(str(data.get("date") or "")),
                time_ist=format_time_ist(str(data.get("time_ist") or data.get("time") or "")),
                status=status,
                seat_layout_url=str(data.get("seat_layout_url") or source_url).strip(),
                showtimes_url=str(data.get("showtimes_url") or source_url).strip(),
                seats=seats,
            )
        )
    # Format C: BookMyShow ShowDetails structure (embedded in __INITIAL_STATE__)
    elif "ShowDetails" in data and isinstance(data["ShowDetails"], list):
        for block in data["ShowDetails"]:
            date = normalize_date(str(block.get("Date") or ""))
            for event in block.get("Event", []):
                ev_title = str(event.get("EventTitle") or movie_default or "Unknown Movie")
                for venue in block.get("Venues", []):
                    v_name = str(venue.get("VenueName") or theatre_default or "Unknown Theatre")
                    for show in venue.get("ShowTimes", []):
                        sid = str(show.get("SessionId") or show.get("ShowTimeCode") or "")
                        screen = str(
                            show.get("Audi")
                            or show.get("ScreenName")
                            or show.get("Attributes")
                            or "Standard"
                        )
                        time_ist = format_time_ist(str(show.get("ShowTime") or ""))
                        avail_flag = str(show.get("AvailStatus") or "1")
                        status = "sold_out" if avail_flag == "0" else "available"
                        showtimes.append(
                            ShowtimeInfo(
                                show_id=sid or f"{v_name}|{screen}|{date}|{time_ist}",
                                movie=ev_title,
                                theatre=v_name,
                                screen=screen,
                                date=date,
                                time_ist=time_ist,
                                status=status,
                                seat_layout_url=str(show.get("SeatLayoutUrl") or ""),
                                showtimes_url=source_url,
                            )
                        )

    # Format D: BookMyShow cinema showDetailsTransformed (venueShowtimesFunctionalApi)
    def _walk_cinema_events(node: Any, ctx_venue: str = "", ctx_vcode: str = "", ctx_date: str = "") -> None:
        if isinstance(node, dict):
            v_info = node.get("Venues") if isinstance(node.get("Venues"), dict) else {}
            v_name = str(v_info.get("VenueName") or node.get("VenueName") or ctx_venue or "").strip()
            v_code = str(v_info.get("VenueCode") or node.get("VenueCode") or ctx_vcode or "").strip()
            d_raw = node.get("Date")
            d_val = normalize_date(str(d_raw.get("DateCode") if isinstance(d_raw, dict) else (d_raw or ctx_date or "")))

            events = node.get("Event")
            if isinstance(events, list):
                for ev in events:
                    if not isinstance(ev, dict):
                        continue
                    ev_title = str(ev.get("EventTitle") or movie_default or "Movie").strip()
                    children = ev.get("ChildEvents") if isinstance(ev.get("ChildEvents"), list) else [ev]
                    for ch in children:
                        if not isinstance(ch, dict):
                            continue
                        ev_code = str(ch.get("EventCode") or ev.get("EventCode") or "").strip()
                        for sh in ch.get("ShowTimes") or []:
                            if not isinstance(sh, dict):
                                continue
                            sid = str(sh.get("SessionId") or sh.get("ShowTimeCode") or "").strip()
                            if not sid:
                                continue
                            audi = str(sh.get("Audi") or sh.get("ScreenName") or "").strip()
                            attrs = str(sh.get("Attributes") or "").strip()
                            screen = f"{audi} ({attrs})".strip() if (audi and attrs and attrs.lower() not in audi.lower()) else (audi or attrs or "Standard")
                            dt_code = str(sh.get("ShowDateTime") or "")[:8]
                            s_date = normalize_date(dt_code) or d_val
                            time_ist = format_time_ist(str(sh.get("ShowTime") or ""))
                            avail_flag = str(sh.get("AvailStatus") or "1").strip()
                            status = "sold_out" if avail_flag == "0" else ("fast_filling" if avail_flag == "2" else "available")
                            parsed_u = parse_bms_url(source_url)
                            city_seg = parsed_u.city.upper() if parsed_u.city else "HYD"
                            vc_final = v_code or parsed_u.venue_code
                            seat_url = (
                                f"https://in.bookmyshow.com/movies/{city_seg}/seat-layout/{ev_code}/{vc_final}/{sid}/{dt_code or s_date.replace('-', '')}"
                                if (ev_code and vc_final and sid)
                                else ""
                            )
                            showtimes.append(
                                ShowtimeInfo(
                                    show_id=sid,
                                    movie=html.unescape(ev_title),
                                    theatre=html.unescape(v_name or vc_final or "Theatre"),
                                    screen=html.unescape(screen),
                                    date=s_date,
                                    time_ist=time_ist,
                                    status=status,
                                    seat_layout_url=seat_url,
                                    showtimes_url=source_url,
                                )
                            )
            for v in node.values():
                if isinstance(v, (dict, list)):
                    _walk_cinema_events(v, v_name, v_code, d_val)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    _walk_cinema_events(item, ctx_venue, ctx_vcode, ctx_date)

    if not showtimes:
        _walk_cinema_events(data)

    if not showtimes:
        parsed_u = parse_bms_url(source_url)
        inferred_movie = movie_default or parsed_u.slug.replace("-", " ").title()
        showtimes = _walk_bms_initial_state(
            data,
            source_url=source_url,
            movie_default=inferred_movie,
            city_default=parsed_u.city.upper() if parsed_u.city else "HYD",
            ctx_event_code=parsed_u.event_code,
        )

    return CheckResult(
        url=source_url,
        url_type=url_type,
        movie=html.unescape(movie_default or (showtimes[0].movie if showtimes else "")),
        theatre=html.unescape(theatre_default or (showtimes[0].theatre if showtimes else "")),
        showtimes=showtimes,
    )


def parse_bms_response(content_type: str, text: str, source_url: str, url_type: str) -> CheckResult:
    """Parse JSON or HTML from BookMyShow (or local mock) into CheckResult."""
    stripped = text.strip()
    if "application/json" in content_type.lower() or stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
            if isinstance(payload, dict):
                return _parse_json_payload(payload, source_url, url_type)
        except json.JSONDecodeError:
            pass

    # Look for embedded JSON in HTML (__INITIAL_STATE__ via raw_decode so ';' inside strings never breaks it)
    decoder = json.JSONDecoder()
    for marker in (
        r"window\.__INITIAL_STATE__\s*=\s*JSON\.parse\(",
        r"window\.__INITIAL_STATE__\s*=\s*",
        r'<script[^>]+id="__NEXT_DATA__"[^>]*>\s*',
        r"window\.__BMS_XHR_STATE__\s*=\s*",
        r'<script[^>]+id="bms-data"[^>]*>\s*',
    ):
        m = re.search(marker, text)
        if not m:
            continue
        idx = m.end()
        # Skip whitespace
        while idx < len(text) and text[idx].isspace():
            idx += 1
        if idx >= len(text):
            continue
        try:
            obj, _ = decoder.raw_decode(text, idx)
            if isinstance(obj, str):
                obj = json.loads(obj)
            if isinstance(obj, dict):
                res = _parse_json_payload(obj, source_url, url_type)
                if res.showtimes:
                    return res
        except (json.JSONDecodeError, ValueError):
            continue

    # Fallback: parse HTML data-showtime / data-seat attributes
    parsed_url = parse_bms_url(source_url)
    title_m = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    page_title = html.unescape(re.sub(r"\s+", " ", title_m.group(1)).strip()) if title_m else ""
    movie_guess = page_title.split("|")[0].replace("BookMyShow", "").strip(" -")

    showtimes: List[ShowtimeInfo] = []
    # Match showtime anchor elements
    for m in re.finditer(
        r'data-session-id="([^"]+)"[^>]*data-date-time="([^"]*)"[^>]*data-screen="([^"]*)"[^>]*data-status="([^"]*)"',
        text,
        re.IGNORECASE,
    ):
        sid, dt_str, screen, st_str = m.groups()
        showtimes.append(
            ShowtimeInfo(
                show_id=sid,
                movie=movie_guess or parsed_url.slug.replace("-", " ").title() or "BookMyShow Listing",
                theatre=parsed_url.venue_code or "Theatre",
                screen=screen or "Standard",
                date=parsed_url.date,
                time_ist=format_time_ist(dt_str),
                status=_normalize_status(st_str),
                showtimes_url=source_url,
            )
        )

    return CheckResult(
        url=source_url,
        url_type=url_type,
        movie=movie_guess,
        theatre=parsed_url.venue_code,
        showtimes=showtimes,
    )


def _fetch_html_with_fallback(
    url: str,
    timeout: int = 20,
    user_agent: str = "",
    custom_cookie: str = "",
) -> str:
    """Fetch HTML via urllib, falling back to Playwright on 403/Cloudflare."""
    try:
        _ct, body = fetch_url_content(
            url,
            timeout=timeout,
            user_agent=user_agent,
            custom_cookie=custom_cookie,
        )
        if "Attention Required! | Cloudflare" not in body and "Sorry, you have been blocked" not in body:
            return body
    except RuntimeError:
        pass
    _ct, body = fetch_html_playwright(url, timeout=max(timeout, 25), user_agent=user_agent)
    return body


def _parse_movies_from_html(movies_html: str, norm_city: str) -> Dict[str, Dict[str, str]]:
    movies_by_code: Dict[str, Dict[str, str]] = {}
    for m in re.finditer(
        r'href=["\'](?:https?://in\.bookmyshow\.com)?(/movies/([^/"\']+)/([^/"\']+)/(ET\d+))/?(?:\?[^"\']*)?["\']',
        movies_html,
        re.IGNORECASE,
    ):
        rel_url, _c, slug, ev_code = m.group(1), m.group(2), m.group(3), m.group(4).upper()
        if ev_code not in movies_by_code:
            movies_by_code[ev_code] = {
                "event_code": ev_code,
                "slug": slug,
                "title": html.unescape(slug.replace("-", " ").title()),
                "url": f"https://in.bookmyshow.com{rel_url}",
            }

    for pat in (
        r'"EventCode"\s*:\s*"(ET\d+)"[^}]{0,500}"EventTitle"\s*:\s*"([^"]+)"',
        r'"eventCode"\s*:\s*"(ET\d+)"[^}]{0,500}"(?:eventTitle|title|name)"\s*:\s*"([^"]+)"',
    ):
        for m in re.finditer(pat, movies_html, re.IGNORECASE):
            ev_code, title = m.group(1).upper(), html.unescape(m.group(2)).strip()
            if not title:
                continue
            if ev_code in movies_by_code:
                movies_by_code[ev_code]["title"] = title
            else:
                slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "movie"
                movies_by_code[ev_code] = {
                    "event_code": ev_code,
                    "slug": slug,
                    "title": title,
                    "url": f"https://in.bookmyshow.com/movies/{norm_city}/{slug}/{ev_code}",
                }
    return movies_by_code


def _parse_theatres_from_html(cinemas_html: str, norm_city: str) -> Dict[str, Dict[str, str]]:
    theatres_by_code: Dict[str, Dict[str, str]] = {}
    for m in re.finditer(
        r'href=["\'](?:https?://in\.bookmyshow\.com)?(/cinemas/([^/"\']+)/([^/"\']+)(?:/buytickets)?/([A-Z0-9]{3,8}))/?(?:\?[^"\']*)?["\']',
        cinemas_html,
        re.IGNORECASE,
    ):
        rel_url, city_seg, slug, v_code = m.group(1), m.group(2), m.group(3), m.group(4).upper()
        if v_code not in theatres_by_code:
            theatres_by_code[v_code] = {
                "venue_code": v_code,
                "slug": slug,
                "name": html.unescape(slug.replace("-", " ").title()),
                "url": f"https://in.bookmyshow.com/cinemas/{city_seg}/{slug}/buytickets/{v_code}",
            }
    for m in re.finditer(
        r'href=["\'](?:https?://in\.bookmyshow\.com)?(/buytickets/([^/"\']+)/cinema-[^-]+-([A-Z0-9]+)-MT)/?(?:\?[^"\']*)?["\']',
        cinemas_html,
        re.IGNORECASE,
    ):
        rel_url, slug, v_code = m.group(1), m.group(2), m.group(3).upper()
        if v_code not in theatres_by_code:
            theatres_by_code[v_code] = {
                "venue_code": v_code,
                "slug": slug,
                "name": html.unescape(slug.replace("-", " ").title()),
                "url": f"https://in.bookmyshow.com{rel_url}",
            }
    for m in re.finditer(
        r'"venueCode"\s*:\s*"([A-Z0-9]{3,8})"[^}]{0,400}"(?:venueName|title|name)"\s*:\s*"([^"]+)"',
        cinemas_html,
        re.IGNORECASE,
    ):
        v_code, v_name = m.group(1).upper(), html.unescape(m.group(2)).strip()
        if not v_name:
            continue
        if v_code in theatres_by_code:
            theatres_by_code[v_code]["name"] = v_name
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", v_name.lower()).strip("-") or v_code.lower()
            theatres_by_code[v_code] = {
                "venue_code": v_code,
                "slug": slug,
                "name": v_name,
                "url": f"https://in.bookmyshow.com/cinemas/{norm_city}/{slug}/buytickets/{v_code}",
            }
    return theatres_by_code


def fetch_city_catalog(
    city: str,
    timeout: int = 20,
    user_agent: str = "",
    custom_cookie: str = "",
    cdp_url: str = "",
) -> Dict[str, Any]:
    """Fetch active movies and theatres for a city from BookMyShow explore pages."""
    norm_city = city.strip().lower()
    desktop_ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    # 1. Movies (use urllib only when a cookie is provided; otherwise single Playwright load)
    movies_by_code: Dict[str, Dict[str, str]] = {}
    movies_err = ""
    movies_url = f"https://in.bookmyshow.com/explore/movies-{norm_city}"
    if custom_cookie:
        try:
            _ct, body = fetch_url_content(
                movies_url, timeout=timeout, user_agent=desktop_ua, custom_cookie=custom_cookie
            )
            if "Attention Required! | Cloudflare" not in body and "Sorry, you have been blocked" not in body:
                movies_by_code = _parse_movies_from_html(body, norm_city)
        except RuntimeError as exc:
            movies_err = str(exc)

    if not movies_by_code:
        try:
            _ct, body = fetch_html_playwright(
                movies_url, timeout=max(timeout, 25), user_agent="", cdp_url=cdp_url
            )
            movies_by_code = _parse_movies_from_html(body, norm_city)
            if movies_by_code:
                movies_err = ""
        except RuntimeError as exc:
            movies_err = str(exc)

    # Brief pause between movies and cinemas requests to avoid back-to-back rate limits
    import time
    time.sleep(1.5)

    # 2. Theatres / Cinemas
    theatres_by_code: Dict[str, Dict[str, str]] = {}
    cinemas_url = f"https://in.bookmyshow.com/{norm_city}/cinemas"
    if custom_cookie:
        try:
            _ct, cbody = fetch_url_content(
                cinemas_url, timeout=timeout, user_agent=desktop_ua, custom_cookie=custom_cookie
            )
            if "Attention Required! | Cloudflare" not in cbody and "Sorry, you have been blocked" not in cbody:
                theatres_by_code = _parse_theatres_from_html(cbody, norm_city)
        except RuntimeError:
            pass

    if not theatres_by_code:
        try:
            _ct, cbody = fetch_html_playwright(
                cinemas_url, timeout=max(timeout, 25), user_agent="", cdp_url=cdp_url
            )
            theatres_by_code = _parse_theatres_from_html(cbody, norm_city)
        except RuntimeError:
            pass

    if not movies_by_code and not theatres_by_code and movies_err:
        raise RuntimeError(movies_err)

    return {
        "city": norm_city,
        "movies": sorted(movies_by_code.values(), key=lambda x: x["title"]),
        "theatres": sorted(theatres_by_code.values(), key=lambda x: x["name"]),
        "warning": movies_err if not movies_by_code and movies_err else "",
    }


def preview_seat_layout(
    url: str,
    timeout: int = 25,
    user_agent: str = "",
    custom_cookie: str = "",
    cdp_url: str = "",
) -> Dict[str, Any]:
    """Fetch a seat-layout URL and group seats by row for interactive UI preview."""
    parsed = parse_bms_url(url)
    if "127.0.0.1" in url or "localhost" in url:
        ct, body = fetch_url_content(url, timeout=timeout, user_agent=user_agent, custom_cookie=custom_cookie)
        res = parse_bms_response(url, ct, body)
    elif parsed.url_type == "seat_layout":
        res = fetch_seat_layout_playwright(url, timeout=timeout, user_agent=user_agent, cdp_url=cdp_url)
    else:
        raise RuntimeError("Please provide a BookMyShow seat-layout URL to preview seats.")

    show = res.showtimes[0] if res.showtimes else None
    seats = show.seats if show else []
    rows_map: Dict[str, List[Dict[str, Any]]] = {}
    for s in seats:
        rows_map.setdefault(s.row, []).append(
            {"label": s.label, "number": s.number, "available": s.available, "category": s.category}
        )

    rows_out = []
    for row_name, row_seats in rows_map.items():
        row_seats.sort(key=lambda x: x["number"])
        rows_out.append(
            {
                "row": row_name,
                "available_count": sum(1 for x in row_seats if x["available"]),
                "seats": row_seats,
            }
        )

    return {
        "url": url,
        "movie": show.movie if show else res.movie,
        "theatre": show.theatre if show else res.theatre,
        "screen": show.screen if show else "",
        "date": show.date if show else "",
        "time_ist": show.time_ist if show else "",
        "total_seats": len(seats),
        "total_available": sum(1 for s in seats if s.available),
        "rows": rows_out,
    }


_PREMIUM_SCREEN_RE = re.compile(
    r"\b(IMAX|4DX|MX4D|DOLBY\s*ATMOS|DOLBY\s*CINEMA|LASER|ICE|LUXE|INSIGNIA|GOLD|RECLINER|EPIQ|PCX|PXL|PLF|SCREEN\s*X|4K|ONYX|DIRECTOR'?S\s*CUT)\b",
    re.IGNORECASE,
)


def classify_screen_tier(screen_name: str, theatre_name: str = "") -> str:
    """Classify a screen as Premium or Normal based on format/venue keywords."""
    combined = f"{screen_name} {theatre_name}".strip()
    return "Premium" if _PREMIUM_SCREEN_RE.search(combined) else "Normal"
