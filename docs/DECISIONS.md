# Decision Log

All architectural, compliance, and operational decisions for Jajaki (v2).

| ID | Decision | Rationale / Accepted Risk |
|---|---|---|
| D1 | Lead sources: OSM, CSV, manual, Places API, and optional Maps scrape. | OSM coverage can be thin. Google Maps ToS on storing names/addresses is a grey area in practice; follow official rules where feasible (D2) and accept the remaining risk explicitly. |
| D2 | Places API: persist `place_id` permanently; store `fetched_at` for other content and refresh manually via a button rather than automatically. | Google Service Specific Terms allow permanent `place_id` storage and 30-day content caching. Manual refresh stays compliant without background cron pre-fetching. |
| D3 | Maps scraper (Playwright) is only used where OSM is empty; 1 result page per query with 3–8 s delay. | Free, but fragile to DOM changes. Keep all selectors isolated in a single module (`app/gmaps.py`). |
| D4 | Display "© OpenStreetMap contributors" (ODbL) attribution on every screen showing OSM data. | License requirement. |
| D5 | Shared/role email addresses (`info@`, `sales@`, etc.) are stored automatically; personal addresses are excluded unless they pass the role filter. | Under Indonesia's UU PDP, shared business inboxes are not personal data. |
| D6 | WhatsApp supports three paths: `wa.me` link (default without hard gate), Cloud API (Meta-approved templates), and Baileys (only for numbers that have already replied). | Opt-in is strongly recommended, not a hard blocker for manual `wa.me` links. |
| D7 | Default sending cap is 20 emails per rolling 24-hour window with a random delay of 60–180 seconds between sends. | Well below personal Gmail limits; not a guarantee against spam filtering. |
| D8 | At-most-once delivery: timeouts or crashed workers move jobs to `unknown` and never auto-retry; retries are manual. | Sending a duplicate outreach email is worse than failing to send one. |
| D9 | Business size is an estimate (`perkiraan`); user-entered `employees` always overrides branch-count heuristics. | Map data does not provide reliable headcount data. |
| D10 | Suppressions are permanent, cross-campaign, and scoped per channel (`email`, `whatsapp`). | Single table handles opt-outs across both channels. |
| D11 | Store timestamps as `timestamptz` in UTC and display in `Asia/Jakarta`. | Consistency across storage, workers, and UI. |
| D12 | Use keyset pagination for lead listings. | Stable while new rows are inserted concurrently. |
| D13 | Configure via environment variables; store OAuth tokens in a `0600` file outside the repo, encrypted (Fernet) when deployed. | Keeps secrets out of version control and protects deployed credentials. |
| D14 | Bind locally to `127.0.0.1`; enforce CSRF and `Host` checks on all forms; require login when publicly deployed. | Prevents third-party sites from triggering local actions or sends. |
| D15 | Retention: soft-delete leads with no interaction for 180 days, hard-purge after 400 days; suppressions are permanent. | Minimizes stored data while preserving audit trail and opt-outs. |
| D16 | No paid deliverability checks (e.g., ZeroBounce); bounces are detected via IMAP and automatically suppressed. | Zero recurring cost. |
| D17 | Follow-up sequences are capped at 2 steps, only for `sent` messages without replies after 4 and 11 days. | More than 3 touches begins to feel like spam. |
| D18 | Use `psycopg[binary]` (psycopg 3) with hand-written SQL in app code and Alembic (using raw SQL migrations) for production schema management. | Keeps runtime queries and PostgreSQL advisory/row locks explicit while providing reproducible schema migrations. |
