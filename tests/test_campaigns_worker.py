"""Phase 7 tests: campaigns, MIME/Gmail sender, and at-most-once worker."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app import outbox
from app.config import Settings
from app.db import LeadInput, apply_schema, upsert_lead
from app.gmail import (
    AuthReconnectRequiredError,
    DemoSender,
    GmailSender,
    SenderError,
    SendResult,
    SendTimeoutError,
    build_mime_message,
)
from app.web import create_app
from app.worker import run_worker_batch

DSN = os.environ.get("TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")


def test_build_mime_message_blocks_header_injection() -> None:
    raw = build_mime_message(
        from_address="saya@contoh.id",
        to_address="info@toko.id",
        subject="Halo Kopi Braga",
        body="Isi pesan.",
    )
    assert b"Subject: Halo Kopi Braga" in raw
    with pytest.raises(ValueError):
        build_mime_message(
            from_address="saya@contoh.id",
            to_address="info@toko.id",
            subject="Halo\r\nBcc: evil@x.com",
            body="Isi pesan.",
        )


def test_gmail_sender_refresh_and_invalid_grant(tmp_path: Path) -> None:
    token_path = tmp_path / "token.json"
    token_path.write_text(
        json.dumps(
            {
                "access_token": "expired-token",
                "refresh_token": "r-tok",
                "client_id": "cid",
                "client_secret": "csec",
            }
        ),
        encoding="utf-8",
    )

    calls = {"send": 0, "token": 0}

    def handler_ok(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com" in str(request.url):
            calls["token"] += 1
            return httpx.Response(200, json={"access_token": "fresh-token"})
        calls["send"] += 1
        if calls["send"] == 1:
            return httpx.Response(401)
        assert request.headers["Authorization"] == "Bearer fresh-token"
        return httpx.Response(200, json={"id": "gm-999"})

    sender = GmailSender(
        from_address="me@contoh.id",
        token_path=token_path,
        client=httpx.Client(transport=httpx.MockTransport(handler_ok)),
    )
    res = sender.send(to_address="info@toko.id", subject="Subjek", body="Halo")
    assert res == SendResult(provider_id="gm-999")
    assert calls == {"send": 2, "token": 1}

    # invalid_grant must instruct user to reconnect Gmail
    def handler_invalid_grant(request: httpx.Request) -> httpx.Response:
        if "oauth2.googleapis.com" in str(request.url):
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(401)

    expired_sender = GmailSender(
        from_address="me@contoh.id",
        token_path=token_path,
        client=httpx.Client(transport=httpx.MockTransport(handler_invalid_grant)),
    )
    with pytest.raises(AuthReconnectRequiredError, match="Hubungkan ulang Gmail"):
        expired_sender.send(to_address="info@toko.id", subject="Subjek", body="Halo")


def test_gmail_sender_timeout_and_429(tmp_path: Path) -> None:
    token_path = tmp_path / "token.json"
    token_path.write_text(json.dumps({"access_token": "ok"}), encoding="utf-8")

    def handler_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    timeout_sender = GmailSender(
        from_address="me@contoh.id",
        token_path=token_path,
        client=httpx.Client(transport=httpx.MockTransport(handler_timeout)),
    )
    with pytest.raises(SendTimeoutError):
        timeout_sender.send(to_address="info@toko.id", subject="S", body="B")

    def handler_429(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429)

    rate_sender = GmailSender(
        from_address="me@contoh.id",
        token_path=token_path,
        client=httpx.Client(transport=httpx.MockTransport(handler_429)),
    )
    with pytest.raises(SenderError, match="429"):
        rate_sender.send(to_address="info@toko.id", subject="S", body="B")


@pytest.fixture
def conn():
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        apply_schema(c)
        for i in range(1, 6):
            upsert_lead(
                c,
                LeadInput(
                    source="manual",
                    source_ref=f"w-{i}",
                    name=f"Usaha {i}",
                    city="Bandung",
                    email=f"info@usaha{i}.id",
                    email_source="manual",
                ),
            )
        yield c


def _enqueue_and_approve(conn, count: int) -> list[int]:
    ids: list[int] = []
    for i in range(1, count + 1):
        assert outbox.enqueue_draft(conn, "camp-1", i, f"info@usaha{i}.id", f"Halo {i}", "Isi")
        oid = conn.execute("SELECT max(id) FROM outbox").fetchone()[0]
        assert outbox.approve(conn, oid)
        ids.append(oid)
    return ids


@requires_db
def test_worker_timeout_becomes_unknown_and_never_resends(conn) -> None:
    _enqueue_and_approve(conn, 1)
    attempts = 0

    class TimeoutFakeSender:
        def send(self, *, to_address: str, subject: str, body: str) -> SendResult:
            nonlocal attempts
            attempts += 1
            raise SendTimeoutError("timeout jaringan")

    s1 = run_worker_batch(conn, TimeoutFakeSender(), daily_cap=10, sleep_fn=lambda _: None)
    assert s1.unknown == 1
    assert attempts == 1

    # Second run must NOT re-claim the unknown message
    s2 = run_worker_batch(conn, DemoSender(), daily_cap=10, sleep_fn=lambda _: None)
    assert (s2.sent, s2.unknown) == (0, 0)
    assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "unknown"


@requires_db
def test_worker_crash_mid_send_restart_never_doubles(conn) -> None:
    ids = _enqueue_and_approve(conn, 1)
    # Simulate worker claiming a job then getting kill -9'd 15 minutes ago
    claimed = outbox.claim_next(conn, 10)
    assert claimed is not None and claimed.id == ids[0]
    conn.execute("UPDATE outbox SET claimed_at = now() - interval '15 minutes' WHERE id = %s", (claimed.id,))

    sent_calls: list[str] = []

    class RecordingSender:
        def send(self, *, to_address: str, subject: str, body: str) -> SendResult:
            sent_calls.append(to_address)
            return SendResult(provider_id="gm-1")

    summary = run_worker_batch(conn, RecordingSender(), daily_cap=10, sleep_fn=lambda _: None)
    assert summary.expired_stuck == 1
    assert summary.sent == 0
    assert sent_calls == []
    assert conn.execute("SELECT status FROM outbox WHERE id = %s", (claimed.id,)).fetchone()[0] == "unknown"


@requires_db
def test_worker_invalid_grant_does_not_fail_message_and_stops(conn) -> None:
    ids = _enqueue_and_approve(conn, 2)

    class InvalidGrantSender:
        def send(self, *, to_address: str, subject: str, body: str) -> SendResult:
            raise AuthReconnectRequiredError("Hubungkan ulang Gmail")

    summary = run_worker_batch(conn, InvalidGrantSender(), daily_cap=10, sleep_fn=lambda _: None)
    assert summary.stopped_reason == "Hubungkan ulang Gmail"
    assert summary.failed == 0
    statuses = [
        row[0] for row in conn.execute("SELECT status FROM outbox WHERE id = ANY(%s)", (ids,)).fetchall()
    ]
    assert statuses == ["approved", "approved"]


@requires_db
def test_worker_stops_after_three_consecutive_errors(conn) -> None:
    _enqueue_and_approve(conn, 4)

    class AlwaysFailSender:
        def send(self, *, to_address: str, subject: str, body: str) -> SendResult:
            raise SenderError("550 ditolak")

    summary = run_worker_batch(conn, AlwaysFailSender(), daily_cap=10, sleep_fn=lambda _: None)
    assert summary.failed == 3
    assert summary.stopped_reason is not None
    assert "3 error berturut-turut" in summary.stopped_reason
    # 4th message must remain approved and untouched
    remaining = conn.execute("SELECT count(*) FROM outbox WHERE status = 'approved'").fetchone()[0]
    assert remaining == 1


@requires_db
def test_campaign_and_outbox_endpoints(conn) -> None:
    client = TestClient(create_app(Settings(database_url=DSN, enforce_csrf=False)))

    # Missing sender identity / contact reason rejected
    bad = client.post(
        "/campaigns",
        data={
            "name": "Camp Bad",
            "subject_template": "Halo $nama",
            "body_template": "Isi",
        },
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "TEMPLATE_INVALID"

    # Valid campaign creation returns preview with STOP line
    ok = client.post(
        "/campaigns",
        data={
            "name": "Camp Bandung",
            "subject_template": "Halo $nama",
            "body_template": "Kami menawarkan solusi untuk $nama di $kota.",
            "sender_identity": "Budi dari PT Solusi",
            "contact_reason": "Menawarkan perangkat kasir kafe",
        },
    )
    assert ok.status_code == 200
    camp_id = ok.json()["id"]
    assert "STOP" in ok.json()["preview"]["body"]
    assert "Budi dari PT Solusi" in ok.json()["preview"]["body"]

    # Create drafts for the 5 leads with email
    d1 = client.post(f"/campaigns/{camp_id}/drafts")
    assert d1.status_code == 200
    assert d1.json()["created"] == 5

    # Idempotent re-draft creates 0 new rows
    d2 = client.post(f"/campaigns/{camp_id}/drafts")
    assert d2.json()["created"] == 0
    assert d2.json()["skipped"] == 5

    # Approve single draft, double click returns NOT_DRAFT
    first_id = conn.execute("SELECT min(id) FROM outbox").fetchone()[0]
    assert client.post(f"/outbox/{first_id}/approve").status_code == 200
    dup = client.post(f"/outbox/{first_id}/approve")
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "NOT_DRAFT"

    # Bulk approve remaining 4 drafts
    bulk = client.post(f"/campaigns/{camp_id}/approve-all")
    assert bulk.status_code == 200
    assert bulk.json()["approved"] == 4

    # Campaigns HTML page renders cleanly
    page = client.get("/campaigns")
    assert page.status_code == 200
    assert "Camp Bandung" in page.text
