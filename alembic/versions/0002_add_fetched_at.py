"""Add fetched_at column to leads for Places content freshness (D2).

Revision ID: 0002_add_fetched_at
Revises: 0001_initial_schema
Create Date: 2026-12-26 21:31:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_add_fetched_at"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS fetched_at timestamptz")


def downgrade() -> None:
    op.execute("ALTER TABLE leads DROP COLUMN IF EXISTS fetched_at")
