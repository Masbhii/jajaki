"""Send queue. Postgres is the lock: daily cap, suppression and at-most-once live here."""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

_QUOTA_LOCK = 7_310_001


@dataclass(frozen=True)
class Job:
    id: int
    to_address: str
    subject: str
    body: str


def enqueue_draft(
    conn: psycopg.Connection, campaign: str, lead_id: int, to_address: str, subject: str, body: str
) -> bool:
    """False if this address is already in the campaign. Suppressed addresses land as 'blocked'."""
    address = to_address.strip().lower()
    with conn.transaction():
        conn.execute("INSERT INTO campaigns (name) VALUES (%s) ON CONFLICT (name) DO NOTHING", (campaign,))
        row = conn.execute(
            "INSERT INTO outbox (campaign, lead_id, to_address, subject, body, status) VALUES ("
            "  %(c)s, %(l)s, %(a)s, %(s)s, %(b)s,"
            "  CASE WHEN EXISTS (SELECT 1 FROM suppressions WHERE address = %(a)s AND channel = 'email')"
            "       THEN 'blocked' ELSE 'draft' END"
            ") ON CONFLICT (campaign, to_address) DO NOTHING RETURNING id",
            {"c": campaign, "l": lead_id, "a": address, "s": subject, "b": body},
        ).fetchone()
    return row is not None


def approve(conn: psycopg.Connection, outbox_id: int) -> bool:
    with conn.transaction():
        cur = conn.execute(
            "UPDATE outbox SET status = 'approved' WHERE id = %s AND status = 'draft'", (outbox_id,)
        )
    return cur.rowcount == 1


def retry(conn: psycopg.Connection, outbox_id: int, *, include_unknown: bool = False) -> bool:
    """Manual resend. 'unknown' is opt-in because a resend may duplicate."""
    allowed = ["failed", "unknown"] if include_unknown else ["failed"]
    with conn.transaction():
        cur = conn.execute(
            "UPDATE outbox SET status = 'approved', error = NULL WHERE id = %s AND status = ANY(%s)",
            (outbox_id, allowed),
        )
    return cur.rowcount == 1


def suppress(conn: psycopg.Connection, address: str, reason: str, channel: str = "email") -> None:
    address = address.strip().lower()
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_QUOTA_LOCK,))
        conn.execute(
            "INSERT INTO suppressions (address, channel, reason) VALUES (%s, %s, %s) "
            "ON CONFLICT (address, channel) DO UPDATE SET reason = EXCLUDED.reason",
            (address, channel, reason),
        )
        if channel == "email":
            conn.execute(
                "UPDATE outbox SET status = 'blocked' "
                "WHERE to_address = %s AND status IN ('draft', 'approved')",
                (address,),
            )


def claim_next(conn: psycopg.Connection, daily_cap: int) -> Job | None:
    """Claim one approved message, or None if the queue is empty or the cap is reached.

    Every claim counts against a rolling 24 h window, whatever its outcome.
    """
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_QUOTA_LOCK,))
        used = conn.execute(
            "SELECT count(*) FROM outbox WHERE claimed_at > clock_timestamp() - interval '24 hours'"
        ).fetchone()
        if used is None or used[0] >= daily_cap:
            return None
        row = conn.execute(
            "UPDATE outbox SET status = 'sending', claimed_at = clock_timestamp(), attempts = attempts + 1 "
            "WHERE id = ("
            "  SELECT o.id FROM outbox o WHERE o.status = 'approved'"
            "  AND NOT EXISTS (SELECT 1 FROM suppressions s"
            "                  WHERE s.address = o.to_address AND s.channel = 'email')"
            "  ORDER BY o.id LIMIT 1 FOR UPDATE SKIP LOCKED"
            ") RETURNING id, to_address, subject, body"
        ).fetchone()
    return Job(*row) if row else None


def finish(
    conn: psycopg.Connection,
    outbox_id: int,
    status: str,
    provider_id: str | None = None,
    error: str | None = None,
) -> bool:
    """status: sent, failed (provider definitely rejected) or unknown (timeout)."""
    if status not in {"sent", "failed", "unknown"}:
        raise ValueError(status)
    with conn.transaction():
        cur = conn.execute(
            "UPDATE outbox SET status = %(s)s, provider_id = %(p)s, error = %(e)s, "
            "sent_at = CASE WHEN %(s)s::text = 'sent' THEN clock_timestamp() END "
            "WHERE id = %(id)s AND status = 'sending'",
            {"s": status, "p": provider_id, "e": error, "id": outbox_id},
        )
    return cur.rowcount == 1


def expire_stuck(conn: psycopg.Connection, minutes: int = 10) -> int:
    """A crashed worker may or may not have sent. Never resend automatically."""
    with conn.transaction():
        cur = conn.execute(
            "UPDATE outbox SET status = 'unknown', error = 'worker tidak menyelesaikan' "
            "WHERE status = 'sending' AND claimed_at < clock_timestamp() - make_interval(mins => %s)",
            (minutes,),
        )
    return cur.rowcount
