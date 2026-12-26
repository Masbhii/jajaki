# Jajaki — B2B Lead Discovery & Compliant Outreach Queue

Jajaki is a Python/PostgreSQL web application for discovering B2B prospects, enriching shared business emails safely, drafting and approving outreach campaigns, and sending email gradually via Gmail with strict concurrency, daily quota, at-most-once, and opt-out guarantees.

## Problem

Small B2B teams and solo operators often piece together spreadsheets, fragile scrapers, and ad-hoc email scripts that fail in predictable ways:
- Crawling arbitrary business websites exposes internal networks to SSRF and DNS rebinding.
- Retrying failed or timed-out email jobs causes duplicate outreach.
- Running parallel workers breaks daily sending caps.
- Opt-out ("STOP") requests get lost across campaigns and channels.

Jajaki puts all queue invariants directly in PostgreSQL (`pg_advisory_xact_lock`, `FOR UPDATE SKIP LOCKED`, `CHECK` and `UNIQUE` constraints) and keeps the UI server-rendered with FastAPI + Jinja2.

## Architecture

```
[OSM Overpass / CSV / Places API / Maps]
                 |
                 v
        PostgreSQL 16+ (leads) <---- [SSRF-safe Crawler (netguard + pinned IP/SNI)]
                 |
                 v
     Campaigns & Strict Templates ---> Outbox Queue (draft -> approved -> sending -> sent/failed/unknown/blocked)
                                              |
                      +-----------------------+-----------------------+
                      v                                               v
         Gmail Worker (at-most-once,                       WhatsApp 3-Path Module
         rolling 24h cap, 60-180s jitter)                  (wa.me / Cloud API / Baileys)
                      |
                      v
         Tracking Pixel (/t/{token}.gif) + IMAP Auto-STOP/Bounce + 2-Step Follow-up (D17)
```

## Quickstart

### Docker Compose (one command)
```bash
docker compose up --build
```
Open `http://127.0.0.1:8000` (both app and PostgreSQL bind strictly to `127.0.0.1`).

### Local Development (Python 3.12+)
```bash
cp .env.example .env
uv venv --python 3.12
uv pip install -e ".[dev]"
uvicorn app.web:app --host 127.0.0.1 --port 8000
```

### Demo Mode
Set `DEMO_MODE=1` in `.env`. All external email and WhatsApp Cloud sends are replaced with no-op simulation (`DemoSender`) so public portfolio demos can never email real recipients.

## Verification & Measured Numbers

Every number below is directly traceable to automated tests or local benchmarks in [docs/QA.md](docs/QA.md):
- **Automated test suite:** `122 passed, 0 skipped` (`FAIL_ON_SKIP=1`) against real PostgreSQL, `ruff check .` and `ruff format --check .` clean.
- **Parallel quota & no-double-claim:** 12 concurrent worker threads competing for a daily cap of 5 across 5 rounds consistently yield exactly 5 unique claims (`tests/test_outbox.py`).
- **1,000-lead pagination latency (`GET /leads?size=50`, 50 runs):** HTML p50 = `40.05 ms`, **p95 = `96.24 ms`** (< 300 ms target); JSON p50 = `40.72 ms`, p95 = `217.03 ms`; peak traced Python heap = `1.31 MB`.
- **Real OSM sample coverage (`bandung_braga`, `amenity=cafe`, 43 elements):** `2.3%` website (1/43), `0.0%` role email (0/43), `4.7%` normalized Indonesian phone (2/43).

## Data Source & Channel Decisions

See [docs/DECISIONS.md](docs/DECISIONS.md) (D1–D18) and [docs/COMPLIANCE.md](docs/COMPLIANCE.md) for the complete decision log covering OSM ODbL attribution, Google Places `place_id` + manual `fetched_at` refresh, Playwright selector isolation, shared-inbox email filtering, and the three WhatsApp paths (`wa.me`, Meta Cloud API, Baileys).

## Limitations

- Public Google OAuth consent screens in "Testing" mode expire refresh tokens after 7 days; Jajaki detects `invalid_grant`, keeps queued jobs `approved`, and prompts `"Hubungkan ulang Gmail"`.
- Email open tracking pixels (`/t/{token}.gif`) are subject to image blocking and proxy prefetching; they are informational only.
- Google Maps DOM scraping (`app/gmaps.py`) is fragile against upstream markup changes; all selectors are isolated in `GMAPS_SELECTORS`.

## Next Steps

- Run live Gmail OAuth desktop flow with a personal test mailbox to confirm end-to-end delivery of 2 self-addressed test emails.
- Verify `docker compose up --build` and GitHub Actions CI (`postgres:16` + `docker build`) on a Docker-enabled host or GitHub runner.
- Record a short walkthrough GIF running in `DEMO_MODE=1`.
