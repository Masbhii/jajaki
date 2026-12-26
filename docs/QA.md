# QA & Measurement Log

Empirical measurements, data coverage checks, and failure drills for Jajaki.

## 1. OpenStreetMap Coverage Measurement (Phase 4)

- **Date:** 2026-12-26
- **Test area:** Central Bandung (`bandung_braga`, bbox `-6.922,107.605,-6.912,107.615`, ~1 km × 1 km)
- **Category:** `amenity=cafe`
- **Saved fixture:** `tests/fixtures/overpass_sample.json` (11,734 bytes)

| Metric | Count | Percentage |
|---|---|---|
| Raw OSM elements | 43 | 100.0% |
| Parsed leads | 43 | 100.0% |
| Leads with `website` | 1 | 2.3% |
| Leads with role `email` in OSM tags | 0 | 0.0% |
| Leads with normalized Indonesian `phone` | 2 | 4.7% |

**Takeaway:** OSM coverage for direct contact fields in Indonesian urban commercial areas is sparse (2.3% website, 0.0% email in this sample). This empirically justifies Google Places / Maps import (Phase 5) and website crawling (Phase 6).

## 2. 1,000-Lead Pagination Latency & Memory Benchmark (Phase 10)

- **Setup:** 1,000 synthetic `osm` leads in local PostgreSQL 18 (`127.0.0.1:55432`), `GET /leads?size=50` executed 50 times each (HTML and JSON) via `FastAPI TestClient` on Python 3.12.16 (Windows).
- **Target:** p95 < 300 ms local.

| Variant | HTML p50 | HTML p95 | JSON p50 | JSON p95 | Peak `tracemalloc` |
|---|---|---|---|---|---|
| Before connection pooling (fresh `psycopg.connect` per request) | 120.04 ms | 430.43 ms | 117.70 ms | 382.71 ms | 1.39 MB |
| After 4-slot `LifoQueue` connection pool in `app/web.py` | **40.05 ms** | **96.24 ms** | **40.72 ms** | **217.03 ms** | **1.31 MB** |

**Takeaway:** Per-request TCP + PostgreSQL auth handshakes pushed p95 above 300 ms on Windows. Adding a 4-connection `LifoQueue` pool cut HTML p95 by 4.5× to 96.24 ms while keeping traced Python heap peak at 1.31 MB.

## 3. Failure Drills

| Drill | Trigger / Simulation | Observed Result | Automated Test Reference |
|---|---|---|---|
| Database unavailable | Invalid DSN (`127.0.0.1:1`) on `GET /health` and `GET /` | `GET /health` returns HTTP `503` with `{"error": {"code": "DB_UNAVAILABLE", ...}}`; `GET /` renders Indonesian error state without crash | `tests/test_health.py::test_health_db_unavailable` |
| Gmail HTTP 429 rate limit | `httpx.MockTransport` returning `429` + 3 consecutive `SenderError`s in worker | `GmailSender` raises `SenderError`; after 3 consecutive errors worker stops with warning and leaves remaining jobs `approved` | `tests/test_campaigns_worker.py::test_gmail_sender_timeout_and_429`, `test_worker_stops_after_three_consecutive_errors` |
| OAuth refresh token expired (`invalid_grant`) | `401` on send followed by `400 {"error": "invalid_grant"}` on token refresh | Raises `AuthReconnectRequiredError("Hubungkan ulang Gmail...")`; worker returns job to `approved` (never permanently failed) and stops immediately | `tests/test_campaigns_worker.py::test_gmail_sender_refresh_and_invalid_grant`, `test_worker_invalid_grant_does_not_fail_message_and_stops` |
| Overpass HTTP 429 / 504 | `httpx.MockTransport` returning `[429, 504, 504]` | Exponential backoff `[1.0s, 2.0s]`, raises `UpstreamBusyError`, `POST /imports/osm` returns HTTP `503 UPSTREAM_BUSY` | `tests/test_imports.py::test_overpass_backoff_on_429_and_504`, `test_import_endpoints_and_leads_page` |
| Worker crash (`kill -9`) mid-send | Job left in `sending` with `claimed_at` 15 min in the past; worker restarted | `expire_stuck` moves job to `unknown`; next worker run does not re-claim or double-send | `tests/test_campaigns_worker.py::test_worker_crash_mid_send_restart_never_doubles` |
| IMAP reply `STOP` / `550` bounce | `process_inbound_messages` receives `STOP` reply and `550 5.1.1` DSN bounce | Both addresses inserted into `suppressions` (`email`); subsequent D17 follow-up skips them automatically | `tests/test_security_lifecycle.py::test_imap_stop_and_bounce_block_followup_sequence` |
