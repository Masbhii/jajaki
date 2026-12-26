"""Initial baseline schema from sql/schema.sql.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-26 21:05:00
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "sql" / "schema.sql"


def upgrade() -> None:
    op.execute(_SCHEMA_PATH.read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS outbox_touch ON outbox")
    op.execute("DROP TRIGGER IF EXISTS leads_touch ON leads")
    op.execute("DROP FUNCTION IF EXISTS touch_updated_at()")
    op.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
