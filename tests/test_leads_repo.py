"""PostgreSQL integration tests for the leads repository."""

from __future__ import annotations

import os

import psycopg
import pytest

from app import outbox
from app.db import (
    LeadInput,
    apply_schema,
    delete_lead,
    get_lead,
    list_leads,
    record_wa_opt_in,
    update_lead_user_fields,
    upsert_lead,
    upsert_leads,
)

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")


@pytest.fixture
def conn():
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        apply_schema(c)
        yield c


def test_reimport_does_not_add_rows_and_preserves_user_edits_and_opt_in(conn) -> None:
    initial = LeadInput(
        source="osm",
        source_ref="node/101",
        name="Kopi Lama",
        city="Bandung",
        phone="+6281234567890",
        email="info@kopilama.id",
        email_source="osm",
    )
    lead_id, inserted = upsert_lead(conn, initial)
    assert inserted is True

    assert update_lead_user_fields(
        conn,
        lead_id,
        name="Kopi Diedit Pengguna",
        email="sales@kopilama.id",
        employees=35,
        size_bucket="menengah",
    )
    assert record_wa_opt_in(conn, lead_id, "Form pameran B2B 2026")

    # Re-import same (source, source_ref) with different name/email and a newly discovered website
    reimport = LeadInput(
        source="osm",
        source_ref="node/101",
        name="Kopi Dari OSM Lagi",
        website="https://kopilama.id",
        phone="+62221234567",
        email="admin@kopilama.id",
        email_source="osm",
        size_bucket="belum diketahui",
    )
    same_id, was_inserted = upsert_lead(conn, reimport)
    assert same_id == lead_id
    assert was_inserted is False
    assert conn.execute("SELECT count(*) FROM leads").fetchone()[0] == 1

    lead = get_lead(conn, lead_id)
    assert lead is not None
    # User edits and opt-in must never be overwritten
    assert lead.name == "Kopi Diedit Pengguna"
    assert lead.email == "sales@kopilama.id"
    assert lead.phone == "+6281234567890"
    assert lead.employees == 35
    assert lead.size_bucket == "menengah"
    assert lead.wa_opt_in_at is not None
    assert lead.wa_opt_in_note == "Form pameran B2B 2026"
    # Previously NULL website gets filled
    assert lead.website == "https://kopilama.id"


def test_batch_upsert_reimport_counts(conn) -> None:
    batch = [
        LeadInput(source="csv", source_ref="row-1", name="Usaha A"),
        LeadInput(source="csv", source_ref="row-2", name="Usaha B"),
    ]
    first = upsert_leads(conn, batch)
    assert (first.inserted, first.updated) == (2, 0)

    second = upsert_leads(conn, batch)
    assert (second.inserted, second.updated) == (0, 2)
    assert conn.execute("SELECT count(*) FROM leads").fetchone()[0] == 2


def test_keyset_pagination_and_search(conn) -> None:
    items = [
        LeadInput(source="manual", source_ref=f"m-{i}", name=f"Toko {i}", city="Jakarta" if i % 2 else "Solo")
        for i in range(1, 8)
    ]
    upsert_leads(conn, items)

    # Soft-delete one lead to verify it is excluded
    conn.execute("UPDATE leads SET deleted_at = now() WHERE source_ref = 'm-4'")

    page1, cursor1 = list_leads(conn, size=3)
    assert [lead.source_ref for lead in page1] == ["m-1", "m-2", "m-3"]
    assert cursor1 == page1[-1].id

    page2, cursor2 = list_leads(conn, after=cursor1, size=3)
    assert [lead.source_ref for lead in page2] == ["m-5", "m-6", "m-7"]
    assert cursor2 is None

    filtered, next_c = list_leads(conn, q="solo", size=10)
    assert [lead.source_ref for lead in filtered] == ["m-2", "m-6"]
    assert next_c is None


def test_delete_lead_cascades_outbox_jobs(conn) -> None:
    lead_id, _ = upsert_lead(
        conn,
        LeadInput(source="manual", source_ref="del-1", name="PT Hapus", email="info@hapus.id"),
    )
    assert outbox.enqueue_draft(conn, "camp-1", lead_id, "info@hapus.id", "Subjek", "Isi")
    assert conn.execute("SELECT count(*) FROM outbox WHERE lead_id = %s", (lead_id,)).fetchone()[0] == 1

    assert delete_lead(conn, lead_id) is True
    assert conn.execute("SELECT count(*) FROM outbox WHERE lead_id = %s", (lead_id,)).fetchone()[0] == 0
    assert get_lead(conn, lead_id) is None
