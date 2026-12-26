"""Data retention job (D15): soft-delete inactive leads after 180d, hard-purge after 400d."""

from __future__ import annotations

from dataclasses import dataclass

import psycopg


@dataclass(frozen=True)
class RetentionSummary:
    soft_deleted: int
    hard_purged: int


def run_retention(
    conn: psycopg.Connection,
    *,
    soft_delete_days: int = 180,
    hard_purge_days: int = 400,
) -> RetentionSummary:
    """Apply D15 retention policy. Suppressions are permanent and never deleted."""
    with conn.transaction():
        soft_cur = conn.execute(
            """
            UPDATE leads
            SET deleted_at = clock_timestamp()
            WHERE deleted_at IS NULL
              AND COALESCE(last_activity_at, created_at)
                  < clock_timestamp() - make_interval(days => %s)
            """,
            (soft_delete_days,),
        )
        purge_cur = conn.execute(
            """
            DELETE FROM leads
            WHERE deleted_at IS NOT NULL
              AND deleted_at < clock_timestamp() - make_interval(days => %s)
            """,
            (hard_purge_days,),
        )
    return RetentionSummary(soft_deleted=soft_cur.rowcount, hard_purged=purge_cur.rowcount)
