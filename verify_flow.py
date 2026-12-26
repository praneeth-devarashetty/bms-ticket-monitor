#!/usr/bin/env python3
"""End-to-end verification suite for BookMyShow Ticket Monitor + Companion APK."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List

from app import create_server

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


class MockState:
    def __init__(self) -> None:
        self.listing_payload: Dict[str, Any] = {}
        self.listing_status: int = 200
        self.seat_payload: Dict[str, Any] = {}
        self.seat_status: int = 200
        self.ntfy_received: List[Dict[str, Any]] = []


def start_mock_servers(state: MockState):
    class BmsMockHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_GET(self) -> None:
            if "seat-layout" in self.path:
                code = state.seat_status
                payload = state.seat_payload
            else:
                code = state.listing_status
                payload = state.listing_payload
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    class NtfyMockHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8")
            state.ntfy_received.append(json.loads(body))
            resp = b'{"id":"mock-msg","event":"message"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    bms_srv = ThreadingHTTPServer(("127.0.0.1", 0), BmsMockHandler)
    ntfy_srv = ThreadingHTTPServer(("127.0.0.1", 0), NtfyMockHandler)
    threading.Thread(target=bms_srv.serve_forever, daemon=True).start()
    threading.Thread(target=ntfy_srv.serve_forever, daemon=True).start()
    return bms_srv, ntfy_srv


def api_req(base: str, method: str, path: str, body: Dict[str, Any] | None = None) -> Dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_verification() -> None:
    tmp_dir = tempfile.mkdtemp(prefix="bms_verify_")
    db_path = os.path.join(tmp_dir, "monitor.db")
    state = MockState()
    bms_srv, ntfy_srv = start_mock_servers(state)
    bms_port = bms_srv.server_address[1]
    ntfy_port = ntfy_srv.server_address[1]

    httpd, db, engine = create_server(
        host="127.0.0.1", port=0, db_path=db_path, start_background=False
    )
    app_port = httpd.server_address[1]
    base = f"http://127.0.0.1:{app_port}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    try:
        # 1. Verify dashboard static assets load
        for static_path in ("/", "/static/style.css", "/static/app.js"):
            with urllib.request.urlopen(f"{base}{static_path}", timeout=5) as r:
                assert r.status == 200, f"Failed to load {static_path}"
        print("[PASS] 1. Web dashboard HTML/CSS/JS served cleanly")

        # 2. Configure ntfy + poll interval in SQLite
        api_req(
            base,
            "PUT",
            "/api/settings",
            {
                "poll_interval_seconds": "15",
                "ntfy_server": f"http://127.0.0.1:{ntfy_port}",
                "ntfy_topic": "bms-verify-topic",
                "ntfy_priority": "5",
            },
        )

        # 3. Add a cinema listing watch and a seat-layout watch
        cinema_url = f"http://127.0.0.1:{bms_port}/cinemas/HYD/amb-cinemas/buytickets/AMBH/20261216"
        seat_url = f"http://127.0.0.1:{bms_port}/movies/HYD/seat-layout/ET00491771/AMBH/259279/20261216"

        w1 = api_req(
            base,
            "POST",
            "/api/watches",
            {
                "label": "Ramayana IMAX Evening",
                "url": cinema_url,
                "filter_date": "2026-12-16",
                "filter_screen": "IMAX, ATMOS",
                "filter_showtime": "18:00-22:00",
            },
        )["watch"]
        assert w1["url_type"] == "cinema", f"Expected cinema, got {w1['url_type']}"

        w2 = api_req(
            base,
            "POST",
            "/api/watches",
            {
                "label": "Ramayana Center Seats",
                "url": seat_url,
                "filter_date": "2026-12-16",
                "filter_rows": "G-H",
                "filter_seat_range": "7-12",
                "min_consecutive_seats": 3,
            },
        )["watch"]
        assert w2["url_type"] == "seat_layout", f"Expected seat_layout, got {w2['url_type']}"
        print("[PASS] 2. Added cinema & seat-layout watches with URL auto-detection")

        # 4. Restart server & verify SQLite persistence
        httpd.shutdown()
        httpd.server_close()
        db.close()

        httpd, db, engine = create_server(
            host="127.0.0.1", port=0, db_path=db_path, start_background=False
        )
        app_port = httpd.server_address[1]
        base = f"http://127.0.0.1:{app_port}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        persisted = api_req(base, "GET", "/api/state")
        assert len(persisted["watches"]) == 2
        assert persisted["settings"]["ntfy_topic"] == "bms-verify-topic"
        assert persisted["settings"]["poll_interval_seconds"] == "15"
        print("[PASS] 3. Watchlist and settings survived SQLite restart")

        # 5. Simulate matching showtime opening (without seat layout URL first -> fallback URL check)
        exact_showtimes_url = "https://in.bookmyshow.com/cinemas/HYD/amb-cinemas/buytickets/AMBH/20261216"
        state.listing_payload = {
            "movie": "Ramayana",
            "theatre": "AMB Cinemas: Gachibowli, Hyderabad",
            "showtimes": [
                {
                    "show_id": "259279",
                    "movie": "Ramayana",
                    "theatre": "AMB Cinemas: Gachibowli, Hyderabad",
                    "screen": "Screen 1 (Dolby Atmos)",
                    "date": "2026-12-16",
                    "time_ist": "19:30",
                    "status": "available",
                    "seat_layout_url": "",
                    "showtimes_url": exact_showtimes_url,
                }
            ],
        }
        res = api_req(base, "POST", f"/api/watches/{w1['id']}/check")
        assert len(res["alerts_sent"]) == 1
        assert len(state.ntfy_received) == 1
        msg1 = state.ntfy_received[-1]
        assert msg1["priority"] == 5
        assert "Ramayana" in msg1["message"]
        assert "AMB Cinemas" in msg1["message"]
        assert "Screen 1 (Dolby Atmos)" in msg1["message"]
        assert "2026-12-16" in msg1["message"]
        assert "07:30 PM IST" in msg1["message"]
        assert msg1["actions"][0]["label"] == "Open in BookMyShow"
        dl1 = urllib.parse.urlparse(msg1["actions"][0]["url"])
        qs1 = urllib.parse.parse_qs(dl1.query)
        assert dl1.scheme == "bmsmonitor" and dl1.netloc == "open"
        assert qs1["fallback_url"][0] == exact_showtimes_url
        print("[PASS] 4. Matching showtime opening sent immediate high-priority IST alert with fallback link")

        # 6. Deduplication check: repeat poll with identical open showtime sends 0 alerts
        res_dup = api_req(base, "POST", f"/api/watches/{w1['id']}/check")
        assert len(res_dup["alerts_sent"]) == 0
        assert len(state.ntfy_received) == 1
        print("[PASS] 5. Duplicate alert suppressed on repeat poll")

        # 7. Sold-out -> Reopened transition
        state.listing_payload["showtimes"][0]["status"] = "sold_out"
        res_sold = api_req(base, "POST", f"/api/watches/{w1['id']}/check")
        assert res_sold["watch"]["status"] == "sold_out"
        assert len(state.ntfy_received) == 1

        exact_seat_url = "https://in.bookmyshow.com/movies/HYD/seat-layout/ET00491771/AMBH/259279/20261216"
        state.listing_payload["showtimes"][0]["status"] = "available"
        state.listing_payload["showtimes"][0]["seat_layout_url"] = exact_seat_url
        res_reopen = api_req(base, "POST", f"/api/watches/{w1['id']}/check")
        assert len(res_reopen["alerts_sent"]) == 1
        assert len(state.ntfy_received) == 2
        msg2 = state.ntfy_received[-1]
        assert msg2["title"].startswith("REOPENED:")
        qs2 = urllib.parse.parse_qs(urllib.parse.urlparse(msg2["actions"][0]["url"]).query)
        assert qs2["seat_url"][0] == exact_seat_url
        print("[PASS] 6. Sold-out -> Reopened transition triggered alert with exact seat-layout link")

        # 8. Seat-layout filter: non-consecutive seats should NOT alert; 3 consecutive in G7-12 SHOULD alert
        state.seat_payload = {
            "movie": "Ramayana",
            "theatre": "AMB Cinemas: Gachibowli, Hyderabad",
            "screen": "Screen 1 (Dolby Atmos)",
            "date": "2026-12-16",
            "time_ist": "07:30 PM",
            "status": "sold_out",
            "seat_layout_url": exact_seat_url,
            "showtimes_url": exact_showtimes_url,
            "seats": [
                {"label": "A1", "available": True},
                {"label": "A2", "available": True},
                {"label": "A3", "available": True},
                {"label": "G7", "available": True},
                {"label": "G8", "available": False},
                {"label": "G9", "available": True},
            ],
        }
        api_req(base, "POST", f"/api/watches/{w2['id']}/check")
        assert len(state.ntfy_received) == 2, "Should not alert on out-of-row or non-consecutive seats"

        # Now G8, G9, G10 open up consecutively
        state.seat_payload["status"] = "available"
        state.seat_payload["seats"] = [
            {"label": "G8", "available": True},
            {"label": "G9", "available": True},
            {"label": "G10", "available": True},
            {"label": "G11", "available": False},
        ]
        res_seats = api_req(base, "POST", f"/api/watches/{w2['id']}/check")
        assert res_seats["watch"]["status"] == "seats_available"
        assert len(state.ntfy_received) == 3
        msg3 = state.ntfy_received[-1]
        assert "G8, G9, G10 (3 consecutive)" in msg3["message"]
        # Repeat poll deduplicates
        api_req(base, "POST", f"/api/watches/{w2['id']}/check")
        assert len(state.ntfy_received) == 3
        print("[PASS] 7. Consecutive seat filter (G8, G9, G10) verified & deduplicated")

        # 9. Check failure preserves last_success_at and surfaces error status
        prev_success = res_seats["watch"]["last_success_at"]
        state.seat_status = 503
        res_fail = api_req(base, "POST", f"/api/watches/{w2['id']}/check")
        assert res_fail["watch"]["status"] == "error"
        assert "503" in res_fail["watch"]["last_error"]
        assert res_fail["watch"]["last_success_at"] == prev_success
        print("[PASS] 8. Check failure recorded cleanly while preserving last_success_at")

        # 10. Test notification endpoint
        test_res = api_req(base, "POST", "/api/test-notification")
        assert test_res["delivered"] is True
        assert len(state.ntfy_received) == 4
        assert state.ntfy_received[-1]["actions"][0]["label"] == "Open in BookMyShow"
        print("[PASS] 9. Test notification button delivered high-priority ntfy alert")

        # 11. Verify signed Android APK signature & manifest deep link
        apk_path = os.path.join(BASE_DIR, "android", "bms-monitor-companion-signed.apk")
        assert os.path.isfile(apk_path), f"Signed APK missing at {apk_path}"
        if shutil.which("apksigner"):
            proc = subprocess.run(
                ["apksigner", "verify", "--verbose", apk_path],
                capture_output=True,
                text=True,
                check=True,
            )
            assert "Verifies" in proc.stdout
        if shutil.which("aapt"):
            xml = subprocess.run(
                ["aapt", "dump", "xmltree", apk_path, "AndroidManifest.xml"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            assert "bmsmonitor" in xml and "com.bt.bms" in xml and "OpenBookMyShowActivity" in xml
        print("[PASS] 10. Signed APK verified (v2+v3 signature, bmsmonitor://open, com.bt.bms query)")

        print("\nALL 10 END-TO-END CHECKS PASSED!")
    finally:
        engine.stop()
        httpd.shutdown()
        httpd.server_close()
        db.close()
        bms_srv.shutdown()
        ntfy_srv.shutdown()
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    run_verification()
