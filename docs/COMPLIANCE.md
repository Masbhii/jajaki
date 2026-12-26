# Data Sources, Channels & Retention Notes

Operational summary of how Jajaki handles external data sources, outreach channels, and data minimization.

## Data Sources
- **OpenStreetMap (Overpass API):** Scoped to small bounding boxes (`<= 0.04 deg²`), cached locally for 7 days, sent with an identifying `User-Agent`, backed off on HTTP `429`/`504`, and attributed with `© OpenStreetMap contributors (ODbL)` on UI screens.
- **CSV & Manual Input:** Validated on upload (max 2 MB, UTF-8/BOM/cp1252, `,`/`;` delimiter) with deterministic deduplication and spreadsheet formula escaping on export (`=`, `+`, `-`, `@`).
- **Google Places API (optional):** Stores `place_id` permanently, records `fetched_at` on place content, uses a minimal `X-Goog-FieldMask`, enforces `PLACES_DAILY_QUOTA`, refreshes only on manual button click (`Segarkan`), and displays `Powered by Google`.
- **Google Maps Scraper (optional):** Restricted to 1 result page per query with 3–8 s delay and isolated selectors (`app/gmaps.py`).

## Contact Filtering & Outreach Channels
- **Shared business emails only:** Automated extraction (`app/contacts.py`) accepts shared/role local-parts (`info@`, `sales@`, `halo@`, `kontak@`, `cs@`, etc.) and excludes personal-looking addresses.
- **Email:** Requires sender identity, reason for contact, human approval (`draft -> approved`), automatic `STOP` opt-out line, rolling 24h cap (default 20), and `gmail.send`-only OAuth scope.
- **WhatsApp:** Three distinct paths: manual `wa.me` click-to-chat (human presses send), official Meta Cloud API (approved templates only), and local Baileys adapter (restricted to numbers that have already replied). Landlines are rejected on all paths.

## Retention & Opt-Out (D10, D15)
- Leads with no activity for **180 days** are soft-deleted (`deleted_at`); soft-deleted leads older than **400 days** are hard-purged (`app/retention.py`).
- `suppressions` records (`email` and `whatsapp`) are permanent and never purged by retention jobs.
