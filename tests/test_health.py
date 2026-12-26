"""Foundation health, v2 schema, and Alembic baseline tests."""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import apply_schema
from app.web import create_app

DSN = os.environ.get("TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_health_db_unavailable() -> None:
    bad_dsn = "postgresql://invalid:invalid@127.0.0.1:1/nonexistent"
    client = TestClient(create_app(Settings(database_url=bad_dsn)))
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json() == {
        "error": {
            "code": "DB_UNAVAILABLE",
            "message": "Database tidak dapat diakses.",
        }
    }


def test_index_renders_db_unavailable_in_indonesian() -> None:
    bad_dsn = "postgresql://invalid:invalid@127.0.0.1:1/nonexistent"
    client = TestClient(create_app(Settings(database_url=bad_dsn)))
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Database tidak dapat diakses" in resp.text


@requires_db
def test_schema_applies_cleanly() -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS alembic_version, events, outbox, campaigns, suppressions, leads")
        apply_schema(conn)
        tables = {
            row[0]
            for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
        }
        assert {"leads", "suppressions", "campaigns", "outbox", "events"}.issubset(tables)


@requires_db
def test_alembic_baseline_upgrade_and_downgrade() -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS alembic_version, events, outbox, campaigns, suppressions, leads")

    alembic_cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", DSN)

    command.upgrade(alembic_cfg, "head")
    with psycopg.connect(DSN, autocommit=True) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
        }
        assert {"leads", "suppressions", "campaigns", "outbox", "events", "alembic_version"}.issubset(tables)

    command.downgrade(alembic_cfg, "base")
    with psycopg.connect(DSN, autocommit=True) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()
        }
        assert not ({"leads", "suppressions", "campaigns", "outbox", "events"} & tables)

    command.upgrade(alembic_cfg, "head")


@requires_db
def test_health_ok() -> None:
    client = TestClient(create_app(Settings(database_url=DSN)))
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": "ok", "demo_mode": False}


@requires_db
def test_index_renders_indonesian_status() -> None:
    client = TestClient(create_app(Settings(database_url=DSN)))
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Sistem siap digunakan" in resp.text
