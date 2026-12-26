"""PostgreSQL connection, schema helpers, and leads repository using psycopg 3."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import psycopg

from app.config import SCHEMA_PATH


@dataclass(frozen=True)
class LeadInput:
    source: str
    source_ref: str
    name: str
    category: str | None = None
    address: str | None = None
    city: str | None = None
    lat: float | None = None
    lon: float | None = None
    website: str | None = None
    phone: str | None = None
    wa_number: str | None = None
    email: str | None = None
    email_source: str | None = None
    size_bucket: str | None = None
    fetched_at: datetime | None = None


@dataclass(frozen=True)
class LeadRecord:
    id: int
    source: str
    source_ref: str
    name: str
    category: str | None
    address: str | None
    city: str | None
    lat: float | None
    lon: float | None
    website: str | None
    phone: str | None
    wa_number: str | None
    email: str | None
    email_source: str | None
    employees: int | None
    size_bucket: str | None
    wa_opt_in_at: datetime | None
    wa_opt_in_note: str | None
    fetched_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class UpsertStats:
    inserted: int
    updated: int


@dataclass(frozen=True)
class CampaignRecord:
    id: int
    name: str
    subject_template: str | None
    body_template: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class OutboxRecord:
    id: int
    campaign: str
    lead_id: int
    to_address: str
    subject: str
    body: str
    status: str
    attempts: int
    error: str | None
    sent_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class SuppressionRecord:
    address: str
    channel: str
    reason: str
    created_at: datetime


@dataclass(frozen=True)
class DashboardCounts:
    draft: int = 0
    approved: int = 0
    sent: int = 0
    replied: int = 0
    unknown: int = 0
    failed: int = 0
    suppressions: int = 0


_LEAD_COLUMNS = (
    "id, source, source_ref, name, category, address, city, lat, lon, "
    "website, phone, wa_number, email, email_source, employees, size_bucket, "
    "wa_opt_in_at, wa_opt_in_note, fetched_at, created_at, updated_at"
)


def get_connection(dsn: str, *, connect_timeout: int = 5) -> psycopg.Connection:
    """Open a new autocommit PostgreSQL connection."""
    return psycopg.connect(dsn, autocommit=True, connect_timeout=connect_timeout)


def check_db_health(dsn: str) -> bool:
    """Return True when PostgreSQL accepts a simple query, False otherwise."""
    try:
        with get_connection(dsn, connect_timeout=3) as conn:
            row = conn.execute("SELECT 1").fetchone()
            return row == (1,)
    except psycopg.Error:
        return False


def apply_schema(conn: psycopg.Connection, schema_path: Path = SCHEMA_PATH) -> None:
    """Apply the idempotent SQL schema to an existing connection."""
    conn.execute(schema_path.read_text(encoding="utf-8"))


def upsert_lead(conn: psycopg.Connection, item: LeadInput) -> tuple[int, bool]:
    """Insert a lead or fill missing fields on (source, source_ref) conflict.

    Never overwrites user-edited non-null fields, employees, or wa_opt_in_* columns.
    Returns (lead_id, inserted).
    """
    email = item.email.strip().lower() if item.email else None
    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO leads (
                source, source_ref, name, category, address, city, lat, lon,
                website, phone, wa_number, email, email_source, size_bucket, fetched_at
            )
            VALUES (
                %(source)s, %(source_ref)s, %(name)s, %(category)s, %(address)s,
                %(city)s, %(lat)s, %(lon)s, %(website)s, %(phone)s,
                %(wa_number)s, %(email)s, %(email_source)s, %(size_bucket)s, %(fetched_at)s
            )
            ON CONFLICT (source, source_ref) DO UPDATE SET
                category = COALESCE(leads.category, EXCLUDED.category),
                address = COALESCE(leads.address, EXCLUDED.address),
                city = COALESCE(leads.city, EXCLUDED.city),
                lat = COALESCE(leads.lat, EXCLUDED.lat),
                lon = COALESCE(leads.lon, EXCLUDED.lon),
                website = COALESCE(leads.website, EXCLUDED.website),
                phone = COALESCE(leads.phone, EXCLUDED.phone),
                wa_number = COALESCE(leads.wa_number, EXCLUDED.wa_number),
                email = COALESCE(leads.email, EXCLUDED.email),
                email_source = COALESCE(leads.email_source, EXCLUDED.email_source),
                size_bucket = COALESCE(leads.size_bucket, EXCLUDED.size_bucket),
                fetched_at = COALESCE(EXCLUDED.fetched_at, leads.fetched_at)
            RETURNING id, (xmax = 0) AS inserted
            """,
            {
                "source": item.source,
                "source_ref": item.source_ref,
                "name": item.name,
                "category": item.category,
                "address": item.address,
                "city": item.city,
                "lat": item.lat,
                "lon": item.lon,
                "website": item.website,
                "phone": item.phone,
                "wa_number": item.wa_number,
                "email": email,
                "email_source": item.email_source if email else None,
                "size_bucket": item.size_bucket,
                "fetched_at": item.fetched_at,
            },
        ).fetchone()
    assert row is not None
    return int(row[0]), bool(row[1])


def upsert_leads(conn: psycopg.Connection, items: Iterable[LeadInput]) -> UpsertStats:
    """Batch-upsert leads in a single transaction, counting inserts and updates."""
    inserted = 0
    updated = 0
    with conn.transaction():
        for item in items:
            _, was_inserted = upsert_lead(conn, item)
            if was_inserted:
                inserted += 1
            else:
                updated += 1
    return UpsertStats(inserted=inserted, updated=updated)


def get_lead(conn: psycopg.Connection, lead_id: int) -> LeadRecord | None:
    row = conn.execute(
        f"SELECT {_LEAD_COLUMNS} FROM leads WHERE id = %s AND deleted_at IS NULL",
        (lead_id,),
    ).fetchone()
    return LeadRecord(*row) if row else None


def list_leads(
    conn: psycopg.Connection,
    *,
    after: int | None = None,
    size: int = 50,
    q: str | None = None,
) -> tuple[list[LeadRecord], int | None]:
    """Keyset-paginated listing of active leads ordered by id ASC (D12)."""
    if after is not None and after < 0:
        raise ValueError("Cursor tidak valid.")
    if not 1 <= size <= 200:
        raise ValueError("Ukuran halaman harus antara 1 dan 200.")

    pattern = f"%{q.strip()}%" if q and q.strip() else None
    rows = conn.execute(
        f"""
        SELECT {_LEAD_COLUMNS}
        FROM leads
        WHERE deleted_at IS NULL
          AND (%(after)s::bigint IS NULL OR id > %(after)s)
          AND (
            %(pattern)s::text IS NULL
            OR name ILIKE %(pattern)s
            OR COALESCE(email, '') ILIKE %(pattern)s
            OR COALESCE(city, '') ILIKE %(pattern)s
            OR COALESCE(category, '') ILIKE %(pattern)s
          )
        ORDER BY id ASC
        LIMIT %(limit)s
        """,
        {"after": after, "pattern": pattern, "limit": size + 1},
    ).fetchall()

    has_more = len(rows) > size
    page = [LeadRecord(*row) for row in rows[:size]]
    next_cursor = page[-1].id if has_more and page else None
    return page, next_cursor


def update_lead_user_fields(
    conn: psycopg.Connection,
    lead_id: int,
    *,
    name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    wa_number: str | None = None,
    employees: int | None = None,
    size_bucket: str | None = None,
) -> bool:
    """Explicit user edit on a lead record."""
    updates: list[str] = []
    params: dict[str, object] = {"id": lead_id}
    if name is not None:
        updates.append("name = %(name)s")
        params["name"] = name.strip()
    if email is not None:
        updates.append("email = %(email)s")
        updates.append("email_source = 'manual'")
        params["email"] = email.strip().lower()
    if phone is not None:
        updates.append("phone = %(phone)s")
        params["phone"] = phone
    if wa_number is not None:
        updates.append("wa_number = %(wa_number)s")
        params["wa_number"] = wa_number
    if employees is not None:
        updates.append("employees = %(employees)s")
        params["employees"] = employees
    if size_bucket is not None:
        updates.append("size_bucket = %(size_bucket)s")
        params["size_bucket"] = size_bucket
    if not updates:
        return False
    with conn.transaction():
        cur = conn.execute(
            f"UPDATE leads SET {', '.join(updates)} WHERE id = %(id)s AND deleted_at IS NULL",
            params,
        )
    return cur.rowcount == 1


def record_wa_opt_in(conn: psycopg.Connection, lead_id: int, note: str) -> bool:
    """Record explicit WhatsApp opt-in with a required provenance note."""
    clean_note = note.strip()
    if not clean_note:
        raise ValueError("Catatan asal persetujuan wajib diisi.")
    with conn.transaction():
        cur = conn.execute(
            "UPDATE leads SET wa_opt_in_at = clock_timestamp(), wa_opt_in_note = %s "
            "WHERE id = %s AND deleted_at IS NULL",
            (clean_note, lead_id),
        )
    return cur.rowcount == 1


def delete_lead(conn: psycopg.Connection, lead_id: int) -> bool:
    """Hard-delete a lead (cascades to outbox and events)."""
    with conn.transaction():
        cur = conn.execute("DELETE FROM leads WHERE id = %s", (lead_id,))
    return cur.rowcount == 1


def save_enriched_email(conn: psycopg.Connection, lead_id: int, email: str | None) -> bool:
    """Persist a scraped role email if the lead does not already have one, and log an audit event."""
    clean = email.strip().lower() if email else None
    with conn.transaction():
        if clean:
            cur = conn.execute(
                "UPDATE leads SET email = COALESCE(email, %(email)s), "
                "email_source = CASE WHEN email IS NULL THEN 'scrape' ELSE email_source END, "
                "last_activity_at = clock_timestamp() "
                "WHERE id = %(id)s AND deleted_at IS NULL",
                {"email": clean, "id": lead_id},
            )
            updated = cur.rowcount == 1
        else:
            updated = False
        conn.execute(
            "INSERT INTO events (lead_id, kind, detail) VALUES (%s, %s, %s)",
            (lead_id, "enrich", "email ditemukan" if clean else "tidak ada email role"),
        )
    return updated


def create_campaign(
    conn: psycopg.Connection,
    *,
    name: str,
    subject_template: str,
    body_template: str,
) -> CampaignRecord:
    clean_name = " ".join(name.split())
    if not clean_name:
        raise ValueError("Nama kampanye wajib diisi.")
    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO campaigns (name, subject_template, body_template)
            VALUES (%s, %s, %s)
            ON CONFLICT (name) DO UPDATE SET
                subject_template = EXCLUDED.subject_template,
                body_template = EXCLUDED.body_template,
                updated_at = clock_timestamp()
            RETURNING id, name, subject_template, body_template, created_at, updated_at
            """,
            (clean_name, subject_template, body_template),
        ).fetchone()
    assert row is not None
    return CampaignRecord(*row)


def get_campaign(conn: psycopg.Connection, campaign_id: int) -> CampaignRecord | None:
    row = conn.execute(
        "SELECT id, name, subject_template, body_template, created_at, updated_at "
        "FROM campaigns WHERE id = %s",
        (campaign_id,),
    ).fetchone()
    return CampaignRecord(*row) if row else None


def list_campaigns(conn: psycopg.Connection) -> list[CampaignRecord]:
    rows = conn.execute(
        "SELECT id, name, subject_template, body_template, created_at, updated_at "
        "FROM campaigns ORDER BY id DESC"
    ).fetchall()
    return [CampaignRecord(*row) for row in rows]


def list_leads_with_email(conn: psycopg.Connection, limit: int = 200) -> list[LeadRecord]:
    rows = conn.execute(
        f"SELECT {_LEAD_COLUMNS} FROM leads "
        "WHERE deleted_at IS NULL AND email IS NOT NULL "
        "ORDER BY id ASC LIMIT %s",
        (limit,),
    ).fetchall()
    return [LeadRecord(*row) for row in rows]


def list_outbox(
    conn: psycopg.Connection, *, campaign: str | None = None, limit: int = 100
) -> list[OutboxRecord]:
    rows = conn.execute(
        "SELECT id, campaign, lead_id, to_address, subject, body, "
        "status, attempts, error, sent_at, created_at "
        "FROM outbox WHERE (%s::text IS NULL OR campaign = %s) ORDER BY id DESC LIMIT %s",
        (campaign, campaign, limit),
    ).fetchall()
    return [OutboxRecord(*row) for row in rows]


def approve_all_drafts(conn: psycopg.Connection, campaign: str) -> int:
    with conn.transaction():
        cur = conn.execute(
            "UPDATE outbox SET status = 'approved' WHERE campaign = %s AND status = 'draft'",
            (campaign,),
        )
    return cur.rowcount


def is_suppressed(conn: psycopg.Connection, address: str, channel: str = "email") -> bool:
    row = conn.execute(
        "SELECT 1 FROM suppressions WHERE address = %s AND channel = %s",
        (address.strip().lower(), channel),
    ).fetchone()
    return row is not None


def log_lead_event(conn: psycopg.Connection, lead_id: int, kind: str, detail: str) -> None:
    with conn.transaction():
        conn.execute(
            "INSERT INTO events (lead_id, kind, detail) VALUES (%s, %s, %s)",
            (lead_id, kind, detail),
        )


def list_suppressions(conn: psycopg.Connection, limit: int = 200) -> list[SuppressionRecord]:
    rows = conn.execute(
        "SELECT address, channel, reason, created_at FROM suppressions ORDER BY created_at DESC LIMIT %s",
        (limit,),
    ).fetchall()
    return [SuppressionRecord(*row) for row in rows]


def get_dashboard_counts(conn: psycopg.Connection) -> DashboardCounts:
    row = conn.execute(
        """
        SELECT
            count(*) FILTER (WHERE status = 'draft'),
            count(*) FILTER (WHERE status = 'approved'),
            count(*) FILTER (WHERE status = 'sent'),
            count(*) FILTER (WHERE replied_at IS NOT NULL),
            count(*) FILTER (WHERE status = 'unknown'),
            count(*) FILTER (WHERE status = 'failed'),
            (SELECT count(*) FROM suppressions)
        FROM outbox
        """
    ).fetchone()
    assert row is not None
    return DashboardCounts(*row)


def count_places_requests_today(conn: psycopg.Connection) -> int:
    row = conn.execute(
        "SELECT count(*) FROM events "
        "WHERE kind = 'places_api' AND created_at > clock_timestamp() - interval '24 hours'"
    ).fetchone()
    assert row is not None
    return int(row[0])


def record_places_request(conn: psycopg.Connection, detail: str) -> None:
    with conn.transaction():
        conn.execute("INSERT INTO events (kind, detail) VALUES ('places_api', %s)", (detail,))


def refresh_place_lead(conn: psycopg.Connection, lead_id: int, refreshed: LeadInput) -> bool:
    """Explicit manual refresh of Places content and fetched_at without touching user opt-in/employees."""
    with conn.transaction():
        cur = conn.execute(
            """
            UPDATE leads SET
                address = COALESCE(%(address)s, address),
                website = COALESCE(%(website)s, website),
                phone = COALESCE(%(phone)s, phone),
                category = COALESCE(%(category)s, category),
                lat = COALESCE(%(lat)s, lat),
                lon = COALESCE(%(lon)s, lon),
                fetched_at = clock_timestamp()
            WHERE id = %(id)s AND source = 'places' AND deleted_at IS NULL
            """,
            {
                "id": lead_id,
                "address": refreshed.address,
                "website": refreshed.website,
                "phone": refreshed.phone,
                "category": refreshed.category,
                "lat": refreshed.lat,
                "lon": refreshed.lon,
            },
        )
    return cur.rowcount == 1
