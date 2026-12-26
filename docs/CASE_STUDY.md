# Case Study: Jajaki (STAR)

## Situation & Task

B2B lead generation tools for small teams often fail on reliability and safety rather than UI polish: scraping without SSRF guards endangers internal services, naive retry loops send duplicate outreach emails, and parallel workers silently breach daily Gmail sending limits. The goal was to build a self-hostable Python 3.12 + PostgreSQL 16+ outreach pipeline with zero paid core dependencies, provable queue invariants, and honest empirical measurements.

## Action & Results (5 Engineering Talking Points)

### 1. Data Sources, Coverage Reality & Licensing
- **Measurement:** Importing a real ~1 km² Overpass sample (`bandung_braga`, `amenity=cafe`, saved in `tests/fixtures/overpass_sample.json`) returned 43 businesses, of which only **2.3% (1/43)** had a website and **0.0% (0/43)** had a role email in OSM tags.
- **Solution:** Built a multi-source ingestion layer (`osm`, `csv`, `manual`, `places`, `gmaps`) with 7-day Overpass caching, mandatory ODbL attribution, permanent `place_id` + manual `fetched_at` refresh for Google Places (D2), and isolated Playwright selectors for fallback Maps scraping (D3).
- **Trade-off rejected:** Relying solely on OSM or auto-refreshing Places via cron. Pure OSM yields too few contacts in Indonesia, while cron-based Places refresh risks unnecessary API spend and pre-fetching policy issues.

### 2. SSRF & Anti-DNS-Rebinding Website Crawler
- **Measurement:** `app/netguard.py` + `app/crawler.py` reject all 10 tested non-public IP ranges (`127.0.0.1`, `10.0.0.0/8`, `169.254.169.254`, `192.168.0.0/16`, `100.64.0.0/10`, `::1`, `::ffff:127.0.0.1`, `fd00::1`, `0.0.0.0`, `224.0.0.1`), abort 10 MB streamed responses at **1 MB**, cap crawls at **3 pages/site** with **1 req/s/host**, and validate every redirect hop with `follow_redirects=False`.
- **Solution:** `pinned_request` rewrites the request URL to the vetted IP while preserving `Host` and TLS `sni_hostname` (`verify=True`).
- **Trade-off rejected:** Checking the hostname once before calling `httpx.get(..., follow_redirects=True)`. That pattern is vulnerable to both open-redirect SSRF (`302 -> http://127.0.0.1`) and DNS rebinding between check and connect.

### 3. At-Most-Once Queue Without Celery or Redis
- **Measurement:** Simulated timeouts and `kill -9` mid-send crashes (`claimed_at` aged > 10 min) transition jobs to `unknown` (`attempts = 1`) and result in **0 duplicate sends** across worker restarts (`tests/test_campaigns_worker.py`).
- **Solution:** Explicit state machine (`draft -> approved -> sending -> sent|failed|unknown|blocked`) in PostgreSQL; `expire_stuck` moves timed-out `sending` jobs to `unknown`, and manual retry requires an explicit `include_unknown=True` opt-in.
- **Trade-off rejected:** Adding Celery + Redis with automatic exponential retries. Automatic retries after a network timeout risk sending the same cold email twice when Gmail already accepted the first request.

### 4. Parallel Rolling 24-Hour Daily Cap
- **Measurement:** **12 concurrent worker threads** racing against a cap of **5** across **5 independent rounds** claimed exactly **5 unique jobs** every round with 0 errors and 0 duplicates (`tests/test_outbox.py`).
- **Solution:** Serialized quota checks and job claims inside a single PostgreSQL transaction using `pg_advisory_xact_lock(7_310_001)` combined with `FOR UPDATE SKIP LOCKED`, counting every `claimed_at` within the rolling 24-hour window regardless of outcome.
- **Trade-off rejected:** Application-level counters or uncoordinated `SELECT count(*)` followed by `UPDATE`. Under concurrency, multiple workers pass the count check simultaneously and exceed the daily cap.

### 5. Cross-Channel Opt-Out & Automated STOP/Bounce Suppression
- **Measurement:** Suppression blocks already-queued drafts/approved jobs, marks future enqueues as `blocked` immediately at insert time, stays isolated per channel (`email` vs `whatsapp`), and prevents D17 follow-ups (day 4 / day 11) after IMAP `STOP` or `550` bounce detection (`tests/test_outbox.py`, `tests/test_security_lifecycle.py`).
- **Solution:** Composite primary key `(address, channel)` in `suppressions`, checked atomically under the same advisory lock used by `claim_next`, and retained permanently even when inactive leads are hard-purged after 400 days (D15).
- **Trade-off rejected:** Filtering opt-outs only at campaign creation time or deleting suppressions during retention cleanup, either of which allows a suppressed recipient to be emailed again later.

## What Went Wrong (Honest Engineering Story)

During Phase 10 benchmarking on 1,000 leads in local PostgreSQL, `GET /leads?size=50` hit **p95 = 430.43 ms** (missing our `< 300 ms` target) even though the SQL query used an indexed keyset scan (`leads_live_idx`). Profiling showed the bottleneck was not SQL at all: opening a brand-new `psycopg.connect()` TCP + authentication handshake on every HTTP request cost ~115 ms per request on Windows. Replacing per-request connections with a 4-slot `LifoQueue` pool inside `create_app` dropped HTML p95 from **430.43 ms to 96.24 ms** (4.5× faster) with zero new dependencies. Similarly, in Phase 4 our first Overpass cache expiry test failed because it compared an injected `now_fn` timestamp against the OS file `mtime`; storing `fetched_at` inside the JSON cache envelope fixed both determinism and cross-OS behavior.
