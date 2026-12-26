"""Phase 10 tests: Argon2 auth, session cookies, rate limiting, DEMO_MODE, and D15 retention."""

from __future__ import annotations

import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import outbox
from app.auth import (
    LoginRateLimiter,
    hash_password,
    make_session_token,
    verify_password,
    verify_session_token,
)
from app.config import Settings
from app.db import LeadInput, apply_schema, upsert_lead
from app.gmail import SendResult
from app.retention import run_retention
from app.web import CSRF_COOKIE, create_app

DSN = os.environ.get("TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")


def test_argon2_and_signed_session_tokens() -> None:
    pw_hash = hash_password("rahasia-kuat-123")
    assert verify_password(pw_hash, "rahasia-kuat-123") is True
    assert verify_password(pw_hash, "salah") is False

    token = make_session_token("admin", "sec", now_fn=lambda: 1000.0)
    assert verify_session_token(token, "sec", now_fn=lambda: 1010.0) == "admin"
    assert verify_session_token(token, "wrong-sec", now_fn=lambda: 1010.0) is None
    assert verify_session_token(token, "sec", now_fn=lambda: 1000.0 + 90_000) is None


def test_login_rate_limiter_throttles_after_five_failures() -> None:
    now = 1000.0
    limiter = LoginRateLimiter(max_attempts=5, window_seconds=300.0, now_fn=lambda: now)
    for _ in range(5):
        assert limiter.is_limited("127.0.0.1") is False
        limiter.record_failure("127.0.0.1")
    assert limiter.is_limited("127.0.0.1") is True
    now += 301.0
    assert limiter.is_limited("127.0.0.1") is False


@requires_db
def test_auth_required_login_rate_limit_and_demo_mode_never_sends_real() -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        apply_schema(conn)
        lid, _ = upsert_lead(
            conn, LeadInput(source="manual", source_ref="d-1", name="Demo Co", email="info@demo.id")
        )
        assert outbox.enqueue_draft(conn, "demo-camp", lid, "info@demo.id", "Halo", "Isi")
        oid = conn.execute("SELECT max(id) FROM outbox").fetchone()[0]
        assert outbox.approve(conn, oid)

    real_sender_called = False

    class ForbiddenRealSender:
        def send(self, *, to_address: str, subject: str, body: str) -> SendResult:
            nonlocal real_sender_called
            real_sender_called = True
            raise AssertionError("Real sender must NEVER be called in DEMO_MODE=1")

    pw_hash = hash_password("pass-benar")
    app = create_app(
        Settings(
            database_url=DSN,
            secret_key="s3cr3t",
            auth_required=True,
            admin_username="admin",
            admin_password_hash=pw_hash,
            demo_mode=True,
        ),
        email_sender=ForbiddenRealSender(),
    )
    client = TestClient(app)

    # Unauthenticated API call blocked; /health remains accessible
    assert client.get("/health").status_code == 200
    assert client.get("/leads", headers={"Accept": "application/json"}).status_code == 401

    # Fetch CSRF token from /login
    login_page = client.get("/login")
    assert login_page.status_code == 200
    csrf = login_page.cookies.get(CSRF_COOKIE)
    assert csrf

    # 5 failed logins trigger 429 RATE_LIMITED on the 6th attempt
    for _ in range(5):
        bad = client.post(
            "/login",
            data={"username": "admin", "password": "salah", "csrf_token": csrf},
        )
        assert bad.status_code == 401
    limited = client.post(
        "/login",
        data={"username": "admin", "password": "pass-benar", "csrf_token": csrf},
    )
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "RATE_LIMITED"

    # Fresh app instance to test valid login + DEMO_MODE worker simulation
    app2 = create_app(
        Settings(
            database_url=DSN,
            secret_key="s3cr3t",
            auth_required=True,
            admin_username="admin",
            admin_password_hash=pw_hash,
            demo_mode=True,
        ),
        email_sender=ForbiddenRealSender(),
    )
    c2 = TestClient(app2)
    csrf2 = c2.get("/login").cookies.get(CSRF_COOKIE)
    ok = c2.post("/login", data={"username": "admin", "password": "pass-benar", "csrf_token": csrf2})
    assert ok.status_code == 200

    # Authenticated /leads works
    assert c2.get("/leads", headers={"Accept": "application/json"}).status_code == 200

    # DEMO_MODE worker simulates send without ever invoking ForbiddenRealSender
    run = c2.post("/worker/run", data={"csrf_token": csrf2})
    assert run.status_code == 200
    assert run.json()["demo_mode"] is True
    assert run.json()["sent"] == 1
    assert real_sender_called is False


@requires_db
def test_retention_soft_deletes_180d_and_hard_purges_400d_keeping_suppressions() -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        apply_schema(conn)
        active_id, _ = upsert_lead(conn, LeadInput(source="manual", source_ref="r-1", name="Aktif"))
        stale_id, _ = upsert_lead(conn, LeadInput(source="manual", source_ref="r-2", name="Stale 200d"))
        ancient_id, _ = upsert_lead(conn, LeadInput(source="manual", source_ref="r-3", name="Purge 450d"))
        outbox.suppress(conn, "info@stop.id", "STOP")

        conn.execute(
            "UPDATE leads SET created_at = now() - interval '200 days' WHERE id = %s",
            (stale_id,),
        )
        conn.execute(
            "UPDATE leads SET created_at = now() - interval '500 days', "
            "deleted_at = now() - interval '450 days' WHERE id = %s",
            (ancient_id,),
        )

        summary = run_retention(conn)
        assert summary.soft_deleted == 1
        assert summary.hard_purged == 1

        assert conn.execute("SELECT deleted_at FROM leads WHERE id = %s", (active_id,)).fetchone()[0] is None
        assert (
            conn.execute("SELECT deleted_at FROM leads WHERE id = %s", (stale_id,)).fetchone()[0] is not None
        )
        assert conn.execute("SELECT count(*) FROM leads WHERE id = %s", (ancient_id,)).fetchone()[0] == 0
        # Suppressions are NEVER deleted by retention (D15)
        assert conn.execute("SELECT count(*) FROM suppressions").fetchone()[0] == 1
