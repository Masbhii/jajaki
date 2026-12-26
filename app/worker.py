"""Outbox worker: expire_stuck -> claim_next -> send -> finish -> random jitter delay."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass

import psycopg

from app import outbox
from app.gmail import AuthReconnectRequiredError, Sender, SenderError, SendTimeoutError

DEFAULT_MIN_DELAY_SECONDS = 60.0
DEFAULT_MAX_DELAY_SECONDS = 180.0
DEFAULT_MAX_CONSECUTIVE_ERRORS = 3


@dataclass
class WorkerSummary:
    expired_stuck: int = 0
    sent: int = 0
    failed: int = 0
    unknown: int = 0
    consecutive_errors: int = 0
    stopped_reason: str | None = None


def _release_on_auth_error(conn: psycopg.Connection, outbox_id: int) -> None:
    """Return a job to 'approved' when OAuth failed before any send call was made."""
    with conn.transaction():
        conn.execute(
            "UPDATE outbox SET status = 'approved', claimed_at = NULL, attempts = GREATEST(attempts - 1, 0) "
            "WHERE id = %s AND status = 'sending'",
            (outbox_id,),
        )


def _log_event(conn: psycopg.Connection, outbox_id: int, kind: str, detail: str) -> None:
    with conn.transaction():
        conn.execute(
            "INSERT INTO events (outbox_id, kind, detail) VALUES (%s, %s, %s)",
            (outbox_id, kind, detail),
        )


def run_worker_batch(
    conn: psycopg.Connection,
    sender: Sender,
    *,
    daily_cap: int = 20,
    stuck_minutes: int = 10,
    min_delay: float = DEFAULT_MIN_DELAY_SECONDS,
    max_delay: float = DEFAULT_MAX_DELAY_SECONDS,
    max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS,
    sleep_fn: Callable[[float], None] = time.sleep,
    rand_fn: Callable[[float, float], float] = random.uniform,
) -> WorkerSummary:
    """Process approved outbox jobs until queue empty, cap hit, auth error, or 3 consecutive errors."""
    summary = WorkerSummary()
    summary.expired_stuck = outbox.expire_stuck(conn, minutes=stuck_minutes)

    while True:
        job = outbox.claim_next(conn, daily_cap)
        if job is None:
            break

        try:
            result = sender.send(to_address=job.to_address, subject=job.subject, body=job.body)
        except AuthReconnectRequiredError as exc:
            _release_on_auth_error(conn, job.id)
            _log_event(conn, job.id, "auth_reconnect_required", str(exc))
            summary.stopped_reason = str(exc)
            break
        except SendTimeoutError as exc:
            outbox.finish(conn, job.id, "unknown", error=str(exc))
            _log_event(conn, job.id, "unknown", "timeout saat kirim")
            summary.unknown += 1
            summary.consecutive_errors += 1
        except SenderError as exc:
            outbox.finish(conn, job.id, "failed", error=str(exc))
            _log_event(conn, job.id, "failed", str(exc))
            summary.failed += 1
            summary.consecutive_errors += 1
        except Exception as exc:  # noqa: BLE001
            outbox.finish(conn, job.id, "unknown", error=f"Error tak terduga: {exc}")
            _log_event(conn, job.id, "unknown", "error tak terduga")
            summary.unknown += 1
            summary.consecutive_errors += 1
        else:
            outbox.finish(conn, job.id, "sent", provider_id=result.provider_id)
            _log_event(conn, job.id, "sent", result.provider_id)
            summary.sent += 1
            summary.consecutive_errors = 0

        if summary.consecutive_errors >= max_consecutive_errors:
            summary.stopped_reason = (
                f"Worker dihentikan setelah {max_consecutive_errors} error berturut-turut."
            )
            break

        delay = rand_fn(min_delay, max_delay)
        if delay > 0:
            sleep_fn(delay)

    return summary
