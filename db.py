"""SQLite persistence layer for BookMyShow Ticket Monitor."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

DEFAULT_SETTINGS: Dict[str, str] = {
    "poll_interval_seconds": "60",
    "ntfy_server": "https://ntfy.sh",
    "ntfy_topic": "",
    "ntfy_token": "",
    "ntfy_priority": "5",
    "request_timeout": "15",
    "custom_cookie": "",
    "cdp_url": "",
    "default_city": "hyderabad",
    "telegram_enabled": "false",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "telegram_discussion_url": "",
    "user_agent": (
        "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
    ),
}


def now_ist_iso() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d %I:%M:%S %p IST")


class Database:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, timeout=15, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS watches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL,
                    url_type TEXT NOT NULL DEFAULT 'movie',
                    filter_date TEXT NOT NULL DEFAULT '',
                    filter_screen TEXT NOT NULL DEFAULT '',
                    filter_showtime TEXT NOT NULL DEFAULT '',
                    filter_rows TEXT NOT NULL DEFAULT '',
                    filter_seat_range TEXT NOT NULL DEFAULT '',
                    filter_theatres TEXT NOT NULL DEFAULT '',
                    row_zone TEXT NOT NULL DEFAULT 'top_50',
                    min_consecutive_seats INTEGER NOT NULL DEFAULT 1,
                    watch_new_shows INTEGER NOT NULL DEFAULT 1,
                    watch_reopened INTEGER NOT NULL DEFAULT 1,
                    watch_single_seat INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'pending',
                    status_detail TEXT NOT NULL DEFAULT 'Waiting for first check',
                    last_checked_at TEXT,
                    last_success_at TEXT,
                    last_error TEXT NOT NULL DEFAULT '',
                    last_error_at TEXT,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_state_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sent_alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    watch_id INTEGER,
                    dedup_key TEXT UNIQUE NOT NULL,
                    alert_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    seat_url TEXT NOT NULL DEFAULT '',
                    fallback_url TEXT NOT NULL DEFAULT '',
                    deep_link TEXT NOT NULL DEFAULT '',
                    delivered INTEGER NOT NULL DEFAULT 0,
                    delivery_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (watch_id) REFERENCES watches(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_sent_alerts_watch_id ON sent_alerts(watch_id);
                CREATE INDEX IF NOT EXISTS idx_sent_alerts_created_at ON sent_alerts(created_at);

                CREATE TABLE IF NOT EXISTS catalog_movies (
                    city TEXT NOT NULL,
                    event_code TEXT NOT NULL,
                    title TEXT NOT NULL,
                    slug TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL,
                    synced_at TEXT NOT NULL,
                    PRIMARY KEY (city, event_code)
                );

                CREATE TABLE IF NOT EXISTS catalog_theatres (
                    city TEXT NOT NULL,
                    venue_code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    slug TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL,
                    synced_at TEXT NOT NULL,
                    PRIMARY KEY (city, venue_code)
                );

                CREATE TABLE IF NOT EXISTS theatre_screens (
                    venue_code TEXT NOT NULL,
                    screen_name TEXT NOT NULL,
                    tier TEXT NOT NULL DEFAULT 'Normal',
                    override_tier TEXT NOT NULL DEFAULT '',
                    last_seen_at TEXT NOT NULL,
                    PRIMARY KEY (venue_code, screen_name)
                );
                """
            )
            for k, v in DEFAULT_SETTINGS.items():
                cur.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (k, v),
                )
            existing_cols = {
                r["name"] for r in cur.execute("PRAGMA table_info(watches)").fetchall()
            }
            for col_name, col_def in (
                ("filter_theatres", "TEXT NOT NULL DEFAULT ''"),
                ("watch_new_shows", "INTEGER NOT NULL DEFAULT 1"),
                ("watch_reopened", "INTEGER NOT NULL DEFAULT 1"),
                ("watch_single_seat", "INTEGER NOT NULL DEFAULT 0"),
                ("row_zone", "TEXT NOT NULL DEFAULT 'top_50'"),
            ):
                if col_name not in existing_cols:
                    cur.execute(f"ALTER TABLE watches ADD COLUMN {col_name} {col_def}")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- Settings ---

    def get_settings(self) -> Dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
            out = dict(DEFAULT_SETTINGS)
            for r in rows:
                out[r["key"]] = r["value"]
            return out

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, str]:
        with self._lock:
            for k, v in updates.items():
                if k in DEFAULT_SETTINGS:
                    self._conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (k, str(v).strip()),
                    )
            self._conn.commit()
            return self.get_settings()

    # --- Watchlist ---

    def _row_to_watch(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        d["watch_new_shows"] = bool(d.get("watch_new_shows", 1))
        d["watch_reopened"] = bool(d.get("watch_reopened", 1))
        d["watch_single_seat"] = bool(d.get("watch_single_seat", 0))
        try:
            d["last_state"] = json.loads(d.get("last_state_json") or "{}")
        except json.JSONDecodeError:
            d["last_state"] = {}
        return d

    def list_watches(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM watches ORDER BY id DESC"
            ).fetchall()
            return [self._row_to_watch(r) for r in rows]

    def get_watch(self, watch_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM watches WHERE id = ?", (watch_id,)
            ).fetchone()
            return self._row_to_watch(row) if row else None

    def create_watch(self, data: Dict[str, Any]) -> Dict[str, Any]:
        ts = now_ist_iso()
        watch_single = bool(data.get("watch_single_seat", False))
        min_consec = 1 if watch_single else max(1, int(data.get("min_consecutive_seats") or 1))
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO watches (
                    label, url, url_type, filter_date, filter_screen,
                    filter_showtime, filter_rows, filter_seat_range, filter_theatres, row_zone,
                    min_consecutive_seats, watch_new_shows, watch_reopened, watch_single_seat,
                    enabled, status, status_detail, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'Waiting for first check', ?, ?)
                """,
                (
                    (data.get("label") or "").strip(),
                    data["url"].strip(),
                    data.get("url_type", "movie"),
                    (data.get("filter_date") or "").strip(),
                    (data.get("filter_screen") or "").strip(),
                    (data.get("filter_showtime") or "").strip(),
                    (data.get("filter_rows") or "").strip(),
                    (data.get("filter_seat_range") or "").strip(),
                    (data.get("filter_theatres") or "").strip(),
                    (data.get("row_zone") or "top_50").strip(),
                    min_consec,
                    1 if data.get("watch_new_shows", True) else 0,
                    1 if data.get("watch_reopened", True) else 0,
                    1 if watch_single else 0,
                    1 if data.get("enabled", True) else 0,
                    ts,
                    ts,
                ),
            )
            self._conn.commit()
            watch_id = cur.lastrowid
            return self.get_watch(int(watch_id))  # type: ignore[return-value]

    def update_watch(self, watch_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        existing = self.get_watch(watch_id)
        if not existing:
            return None
        allowed = {
            "label",
            "url",
            "url_type",
            "filter_date",
            "filter_screen",
            "filter_showtime",
            "filter_rows",
            "filter_seat_range",
            "filter_theatres",
            "row_zone",
            "min_consecutive_seats",
            "watch_new_shows",
            "watch_reopened",
            "watch_single_seat",
            "enabled",
            "status",
            "status_detail",
        }
        fields: List[str] = []
        values: List[Any] = []
        for k in allowed:
            if k in data:
                val = data[k]
                if k in {"enabled", "watch_new_shows", "watch_reopened", "watch_single_seat"}:
                    val = 1 if val else 0
                elif k == "min_consecutive_seats":
                    val = max(1, int(val or 1))
                elif isinstance(val, str):
                    val = val.strip()
                fields.append(f"{k} = ?")
                values.append(val)
        if not fields:
            return existing
        fields.append("updated_at = ?")
        values.append(now_ist_iso())
        values.append(watch_id)
        with self._lock:
            self._conn.execute(
                f"UPDATE watches SET {', '.join(fields)} WHERE id = ?", values
            )
            self._conn.commit()
        return self.get_watch(watch_id)

    def delete_watch(self, watch_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM watches WHERE id = ?", (watch_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def record_check_success(
        self,
        watch_id: int,
        status: str,
        status_detail: str,
        state: Dict[str, Any],
        auto_label: Optional[str] = None,
    ) -> None:
        ts = now_ist_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT label FROM watches WHERE id = ?", (watch_id,)
            ).fetchone()
            label_clause = ""
            params: List[Any] = [
                status,
                status_detail,
                ts,
                ts,
                json.dumps(state),
                ts,
            ]
            if row and not (row["label"] or "").strip() and auto_label:
                label_clause = ", label = ?"
                params.append(auto_label.strip())
            params.append(watch_id)
            self._conn.execute(
                f"""
                UPDATE watches
                SET status = ?,
                    status_detail = ?,
                    last_checked_at = ?,
                    last_success_at = ?,
                    last_error = '',
                    consecutive_failures = 0,
                    last_state_json = ?,
                    updated_at = ?
                    {label_clause}
                WHERE id = ?
                """,
                params,
            )
            self._conn.commit()

    def record_check_failure(self, watch_id: int, error_message: str) -> None:
        ts = now_ist_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE watches
                SET status = 'error',
                    status_detail = ?,
                    last_checked_at = ?,
                    last_error = ?,
                    last_error_at = ?,
                    consecutive_failures = consecutive_failures + 1,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    f"Check failed: {error_message}",
                    ts,
                    error_message,
                    ts,
                    ts,
                    watch_id,
                ),
            )
            self._conn.commit()

    # --- Alerts & Deduplication ---

    def has_sent_alert(self, dedup_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM sent_alerts WHERE dedup_key = ?", (dedup_key,)
            ).fetchone()
            return row is not None

    def record_alert(
        self,
        watch_id: Optional[int],
        dedup_key: str,
        alert_type: str,
        title: str,
        body: str,
        seat_url: str,
        fallback_url: str,
        deep_link: str,
        delivered: bool,
        delivery_error: str = "",
    ) -> Optional[Dict[str, Any]]:
        ts = now_ist_iso()
        with self._lock:
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO sent_alerts (
                        watch_id, dedup_key, alert_type, title, body,
                        seat_url, fallback_url, deep_link,
                        delivered, delivery_error, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        watch_id,
                        dedup_key,
                        alert_type,
                        title,
                        body,
                        seat_url,
                        fallback_url,
                        deep_link,
                        1 if delivered else 0,
                        delivery_error,
                        ts,
                    ),
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM sent_alerts WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
                return dict(row) if row else None
            except sqlite3.IntegrityError:
                # Duplicate dedup_key
                return None

    def list_alerts(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM sent_alerts ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["delivered"] = bool(d["delivered"])
                out.append(d)
            return out

    # --- City Catalog ---

    def add_catalog_movie(
        self,
        city: str,
        event_code: str,
        title: str,
        slug: str,
        url: str,
    ) -> Dict[str, Any]:
        norm_city = city.strip().lower()
        ts = now_ist_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO catalog_movies (city, event_code, title, slug, url, synced_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (norm_city, event_code, title.strip(), slug, url.strip(), ts),
            )
            self._conn.commit()
        return self.get_city_catalog(norm_city)

    def save_city_catalog(
        self,
        city: str,
        movies: List[Dict[str, str]],
        theatres: List[Dict[str, str]],
    ) -> Dict[str, Any]:
        norm_city = city.strip().lower()
        ts = now_ist_iso()
        with self._lock:
            if movies:
                self._conn.execute("DELETE FROM catalog_movies WHERE city = ?", (norm_city,))
                for m in movies:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO catalog_movies (city, event_code, title, slug, url, synced_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            norm_city,
                            m["event_code"],
                            m["title"],
                            m.get("slug", ""),
                            m["url"],
                            ts,
                        ),
                    )
            if theatres:
                self._conn.execute("DELETE FROM catalog_theatres WHERE city = ?", (norm_city,))
                for t in theatres:
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO catalog_theatres (city, venue_code, name, slug, url, synced_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            norm_city,
                            t["venue_code"],
                            t["name"],
                            t.get("slug", ""),
                            t["url"],
                            ts,
                        ),
                    )
            self._conn.commit()
        return self.get_city_catalog(norm_city)

    def get_city_catalog(self, city: str) -> Dict[str, Any]:
        norm_city = city.strip().lower()
        with self._lock:
            movies = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT event_code, title, slug, url, synced_at FROM catalog_movies WHERE city = ? ORDER BY title",
                    (norm_city,),
                ).fetchall()
            ]
            theatres = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT venue_code, name, slug, url, synced_at FROM catalog_theatres WHERE city = ? ORDER BY name",
                    (norm_city,),
                ).fetchall()
            ]
            synced_at = (
                movies[0]["synced_at"]
                if movies
                else (theatres[0]["synced_at"] if theatres else "")
            )
            return {
                "city": norm_city,
                "movies": movies,
                "theatres": theatres,
                "synced_at": synced_at,
            }

    # --- Theatre -> Screens Mapping ---

    def upsert_theatre_screens(
        self, venue_code: str, screens: List[Dict[str, str]]
    ) -> None:
        v_code = venue_code.strip().upper()
        if not v_code or not screens:
            return
        ts = now_ist_iso()
        with self._lock:
            for sc in screens:
                sname = (sc.get("screen_name") or "").strip()
                if not sname:
                    continue
                tier = sc.get("tier") or "Normal"
                self._conn.execute(
                    """
                    INSERT INTO theatre_screens (venue_code, screen_name, tier, last_seen_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(venue_code, screen_name) DO UPDATE SET
                        tier = CASE
                            WHEN theatre_screens.tier = 'Premium' OR excluded.tier = 'Premium' THEN 'Premium'
                            ELSE 'Normal'
                        END,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (v_code, sname, tier, ts),
                )
            self._conn.commit()

    def get_theatre_screens(
        self, venue_codes: Optional[List[str]] = None
    ) -> Dict[str, List[Dict[str, Any]]]:
        with self._lock:
            if venue_codes:
                norm_codes = [c.strip().upper() for c in venue_codes if c.strip()]
                if not norm_codes:
                    return {}
                placeholders = ",".join("?" for _ in norm_codes)
                rows = self._conn.execute(
                    f"""
                    SELECT venue_code, screen_name, tier, override_tier, last_seen_at
                    FROM theatre_screens
                    WHERE venue_code IN ({placeholders})
                    ORDER BY screen_name
                    """,
                    norm_codes,
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT venue_code, screen_name, tier, override_tier, last_seen_at
                    FROM theatre_screens
                    ORDER BY venue_code, screen_name
                    """
                ).fetchall()

        out: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            d = dict(r)
            d["effective_tier"] = d["override_tier"] or d["tier"]
            out.setdefault(d["venue_code"], []).append(d)
        return out

    def set_screen_override_tier(
        self, venue_code: str, screen_name: str, override_tier: str
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE theatre_screens
                SET override_tier = ?
                WHERE venue_code = ? AND screen_name = ?
                """,
                (override_tier.strip(), venue_code.strip().upper(), screen_name.strip()),
            )
            self._conn.commit()
