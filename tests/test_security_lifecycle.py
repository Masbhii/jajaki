"""Phase 9 tests: CSRF, Host guard, XSS/CSV safety, pixel tracking, IMAP STOP/bounce, follow-up."""

from __future__ import annotations

import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import outbox
from app.config import Settings
from app.db import LeadInput, apply_schema, upsert_lead
from app.followup import enqueue_due_followups
from app.leads import escape_csv_cell
from app.templating import render_subject
from app.tracking import GIF_1X1, InboundMessage, make_tracking_token, process_inbound_messages
from app.web import CSRF_COOKIE, create_app

DSN = os.environ.get("TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")


def test_csv_formula_escape_prefixes_dangerous_characters() -> None:
    assert escape_csv_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
    assert escape_csv_cell("+1+1") == "'+1+1"
    assert escape_csv_cell("-2+3") == "'-2+3"
    assert escape_csv_cell("@SUM(A1:A2)") == "'@SUM(A1:A2)"
    assert escape_csv_cell("PT Kopi Aman") == "PT Kopi Aman"
    assert escape_csv_cell(None) == ""


@pytest.fixture
def conn():
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        apply_schema(c)
        yield c


@requires_db
def test_host_header_and_csrf_protection(conn) -> None:
    app = create_app(Settings(database_url=DSN, secret_key="test-secret"))
    client = TestClient(app)

    # Disallowed Host header rejected
    bad_host = client.get("/health", headers={"Host": "evil.example"})
    assert bad_host.status_code == 403
    assert bad_host.json()["error"]["code"] == "HOST_NOT_ALLOWED"

    # POST without CSRF token rejected
    no_csrf = client.post("/suppressions", data={"address": "info@a.id", "reason": "STOP"})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"]["code"] == "CSRF_INVALID"

    # GET sets CSRF cookie; POST with matching token succeeds
    page = client.get("/suppressions")
    assert page.status_code == 200
    token = page.cookies.get(CSRF_COOKIE)
    assert token

    ok = client.post(
        "/suppressions",
        data={"address": "info@a.id", "reason": "STOP", "channel": "email", "csrf_token": token},
    )
    assert ok.status_code == 200
    assert ok.json()["address"] == "info@a.id"

    # Invalid address rejected with ADDRESS_INVALID
    bad_addr = client.post(
        "/suppressions",
        data={"address": "bukan-email", "channel": "email", "csrf_token": token},
    )
    assert bad_addr.status_code == 400
    assert bad_addr.json()["error"]["code"] == "ADDRESS_INVALID"


@requires_db
def test_xss_autoescape_header_injection_and_csv_export(conn) -> None:
    evil_name = "<script>alert(1)</script>\r\nBcc: evil@x.com"
    formula_name = '=HYPERLINK("http://evil.example")'
    upsert_lead(conn, LeadInput(source="manual", source_ref="x-1", name=evil_name, email="info@x.id"))
    upsert_lead(conn, LeadInput(source="manual", source_ref="x-2", name=formula_name))

    # Subject rendering strips newlines so no email header injection occurs
    subject = render_subject("Halo $nama", {"nama": evil_name})
    assert "\r" not in subject and "\n" not in subject

    client = TestClient(create_app(Settings(database_url=DSN)))
    html = client.get("/leads").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html

    csv_resp = client.get("/leads/export.csv")
    assert csv_resp.status_code == 200
    assert "'=HYPERLINK" in csv_resp.text


@requires_db
def test_tracking_pixel_records_open_only_once(conn) -> None:
    lead_id, _ = upsert_lead(
        conn, LeadInput(source="manual", source_ref="p-1", name="Toko Pixel", email="info@pixel.id")
    )
    assert outbox.enqueue_draft(conn, "c-pixel", lead_id, "info@pixel.id", "Subjek", "Isi")
    outbox_id = conn.execute("SELECT max(id) FROM outbox").fetchone()[0]

    secret = "pixel-secret-key"
    token = make_tracking_token(outbox_id, secret)
    client = TestClient(create_app(Settings(database_url=DSN, secret_key=secret)))

    r1 = client.get(f"/t/{token}.gif")
    assert r1.status_code == 200
    assert r1.content == GIF_1X1
    first_opened = conn.execute("SELECT opened_at FROM outbox WHERE id = %s", (outbox_id,)).fetchone()[0]
    assert first_opened is not None

    # Second load must NOT overwrite opened_at or duplicate opened event
    r2 = client.get(f"/t/{token}.gif")
    assert r2.status_code == 200
    second_opened = conn.execute("SELECT opened_at FROM outbox WHERE id = %s", (outbox_id,)).fetchone()[0]
    assert second_opened == first_opened
    event_count = conn.execute(
        "SELECT count(*) FROM events WHERE outbox_id = %s AND kind = 'opened'", (outbox_id,)
    ).fetchone()[0]
    assert event_count == 1


@requires_db
def test_imap_stop_and_bounce_block_followup_sequence(conn) -> None:
    ids = []
    for i in range(1, 4):
        lid, _ = upsert_lead(
            conn,
            LeadInput(source="manual", source_ref=f"f-{i}", name=f"Usaha {i}", email=f"info@u{i}.id"),
        )
        ids.append(lid)
        assert outbox.enqueue_draft(conn, "camp-utama", lid, f"info@u{i}.id", "Halo", "Isi")
        oid = conn.execute("SELECT max(id) FROM outbox").fetchone()[0]
        assert outbox.approve(conn, oid)
        job = outbox.claim_next(conn, 10)
        assert job is not None
        assert outbox.finish(conn, job.id, "sent", f"gm-{i}")
        conn.execute("UPDATE outbox SET sent_at = now() - interval '5 days' WHERE id = %s", (job.id,))

    # Lead 1 replies STOP via IMAP; Lead 3 bounces with 550
    summary = process_inbound_messages(
        conn,
        [
            InboundMessage(from_address="info@u1.id", subject="Re: Halo", body="Tolong STOP email ini."),
            InboundMessage(
                from_address="mailer-daemon@googlemail.com",
                subject="Delivery Status Notification (Failure)",
                body="550 5.1.1 The email account info@u3.id does not exist.",
            ),
        ],
    )
    assert summary.stopped == 1
    assert summary.bounced == 1

    # Step 1 follow-up (due after 4 days) must ONLY enqueue Lead 2!
    created = enqueue_due_followups(
        conn,
        base_campaign="camp-utama",
        step=1,
        subject_template="Tindak lanjut untuk $nama",
        body_template="Halo kembali tim $nama.",
    )
    assert created == 1
    fu_addresses = [
        row[0]
        for row in conn.execute(
            "SELECT to_address FROM outbox WHERE campaign = 'camp-utama [FU-1]'"
        ).fetchall()
    ]
    assert fu_addresses == ["info@u2.id"]
