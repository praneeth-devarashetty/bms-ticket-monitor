# BookMyShow Ticket & Seat Availability Monitor

A self-hosted **Python + SQLite** watchlist monitor for BookMyShow with a clean glassmorphic web dashboard, real-time state diffing, **Telegram Channel** auto-posting, high-priority **ntfy** mobile push alerts, and a companion **Android APK** that deep-links straight into the BookMyShow app.

> Built for personal availability monitoring—seat selection and checkout always remain manual in BookMyShow.

---

## Key Features

- **Real-Time State Diffing & Deduplication (SQLite)**
  - Detects **new showtimes**, **sold-out → reopened** transitions, and **individual cancelled/newly released seats**.
  - Persists state and alert history in `data/monitor.db` to prevent duplicate spam across polls and restarts.
- **Multi-Format Cinema Enrichment**
  - Movie listing pages on BookMyShow often return only the default format (e.g., 2D) and omit separate event codes (such as **PCX**, **3D**, **Dolby Cinema**, or **IMAX**).
  - When targeting specific theatre(s), the engine also fetches theatre-level cinema pages and merges matching-movie shows by `SessionId` to capture every format and physical screen name.
- **Two-Phase Parallel Polling**
  - Dispatches showtime open/reopen alerts immediately without waiting on heavier seat-layout checks.
- **Granular Filtering**
  - Watch by **movie**, **cinema**, or direct **seat-layout** URL.
  - Filter by **multiple dates**, **theatre(s)**, **physical screen(s)**, **showtime (IST)**, **row zones** (`Top 65%`, `Top 50%`, `Top 35%`, `Middle`, `All Rows`, or custom rows like `A, A-N`), **seat range**, and **minimum consecutive seats**.
- **Dual Alert Delivery (Zero Extra Python Deps)**
  - **Telegram Channel Auto-Post**: Sends alerts via the Telegram Bot API with inline **Open in BookMyShow** and optional **Discussion / Feedback** buttons.
  - **ntfy Mobile Push**: High-priority lock-screen notifications over mobile data with one-tap deep links via the companion Android app.
- **Self-Hosted Web Dashboard**
  - Manage watches, **City Catalog & Quick Pick** (preloaded from `data/*.json`), **Preview Seats**, and notification settings in a responsive Apple-style clear glass UI.

---

## Tech Stack

- **Backend:** Python 3.9+ standard library (`http.server`, `sqlite3`, `urllib.request`, `threading`)
- **Optional Browser Engine:** Playwright (fallback when HTTP requests are blocked)
- **Frontend:** Vanilla HTML, CSS, JavaScript (served locally from `static/`)
- **Alerting:** Telegram Bot API & ntfy
- **Mobile Companion:** Single-activity Android APK (`android/`)

---

## Quick Setup

### 1. Install Optional Dependencies & Start the Dashboard
The core server, SQLite persistence, Telegram Bot API sender, and `ntfy` sender use only Python's standard library. For **Windows timezone support** and **live seat-layout parsing / Cloudflare 403 fallback**, install:

```bash
pip install playwright tzdata
playwright install chromium
```

Then start the web dashboard:

```bash
python app.py
```

Open **http://127.0.0.1:8765** in your browser. All watchlist entries, settings, and deduplication history are stored locally in `data/monitor.db` (ignored by Git).

Optional CLI flags:
```bash
python app.py --host 127.0.0.1 --port 8765 --db data/monitor.db
```

### 2. Configure Telegram Channel Alerts (Optional, Free)
1. Message **`@BotFather`** on Telegram, run `/newbot`, and copy your **Bot Token**.
2. Add the bot as an **Administrator** of your public Telegram channel with **Post Messages** enabled.
3. In the dashboard under **Settings**:
   - Check **Enable Telegram Channel Auto-Post**.
   - Paste your **Bot Token** and channel **`@username`** (or numeric Chat ID).
   - *(Optional)* Paste your feedback group invite link (`https://t.me/+...`) to attach a **Discussion / Feedback** button to every alert post.
   - Click **Save Settings** and verify with **Send Test Telegram Post**.

### 3. Configure ntfy & Android Companion APK (Optional)
1. Install **ntfy** on Android (Google Play / F-Droid) and subscribe to a unique private topic.
2. In the dashboard **Settings**, enter the same **ntfy Topic** and **Poll Interval**, then click **Save Settings**.
3. Transfer `android/bms-monitor-companion-signed.apk` to your phone and install it so tapping **Open in BookMyShow** jumps directly into the BookMyShow app (`com.bt.bms`).
4. Click **Send Test Notification** to confirm end-to-end delivery.

---

## Watch & Filter Options

| Filter | Examples / Notes |
| --- | --- |
| **Date** | Single or multiple `YYYY-MM-DD` dates |
| **Theatre** | Pick one or more theatres from the synced catalog |
| **Screen** | Physical screen names (`SCREEN 6`, `SCREEN 4`, `Dolby Cinema`, etc.) |
| **Showtime (IST)** | Exact time (`07:30 PM`, `19:30`) or range (`18:00-22:00`) |
| **Row Zone** | `Top 50%` (default), `Top 65%`, `Top 35%`, `Middle`, `All Rows`, or custom (`A, C-F`) |
| **Seat Range** | Numeric seat range (e.g., `5-15`) |
| **Consecutive Seats** | Minimum adjacent open seats in the same row |

> **Tip on bot protection:** If BookMyShow returns HTTP 403, the dashboard records the failure cleanly while preserving your last successful check timestamp. You can configure a browser `Cookie` header or CDP endpoint in **Settings** if needed.

---

## Project Structure

```text
├── app.py                # HTTP server, MonitorEngine, two-phase polling, cinema enrichment
├── bms_parser.py         # BookMyShow URL/HTML/seat-layout parser and fetchers
├── db.py                 # SQLite persistence layer (settings, watches, catalog, alerts)
├── notifier.py           # ntfy & Telegram Bot API notification senders
├── export_catalog.py     # Theatre/screen catalog export helper
├── sync_screens.ps1      # PowerShell helper to sync theatre screen mappings
├── verify_flow.py        # Automated end-to-end verification suite
├── static/               # Web dashboard (index.html, app.js, style.css)
├── android/              # Android companion app source & signed APK
└── data/                 # Tracked JSON catalogs (runtime *.db & logs are gitignored)
```

---

## Verification

Run the end-to-end verification suite (spins up local mock BookMyShow and ntfy servers, validates SQLite persistence, showtime openings, sold-out reopenings, consecutive-seat filtering, deduplication, failure handling, and APK signature/manifest):

```bash
python verify_flow.py
```

---

## Disclaimer

This project is intended solely for **personal ticket-availability notifications**. It does **not** automate ticket booking, seat blocking, or payment. Respect BookMyShow's terms of service and avoid aggressive polling intervals.
