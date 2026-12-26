import os
import threading
from pathlib import Path

import psycopg
import pytest

from app import outbox

DSN = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")


@pytest.fixture
def conn():
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        c.execute((Path(__file__).parents[1] / "sql" / "schema.sql").read_text())
        c.execute(
            "INSERT INTO leads (source, source_ref, name) "
            "SELECT 'manual', g::text, 'L' || g FROM generate_series(1, 20) g"
        )
        yield c


def fill(c, n=20):
    for i in range(1, n + 1):
        assert outbox.enqueue_draft(c, "c1", i, f"info@x{i}.example", "s", "b")
    for (oid,) in c.execute("SELECT id FROM outbox ORDER BY id").fetchall():
        assert outbox.approve(c, oid)


def test_duplicate_and_draft_not_sent(conn):
    assert outbox.enqueue_draft(conn, "c1", 1, "Info@A.example", "s", "b")
    assert not outbox.enqueue_draft(conn, "c1", 2, "info@a.example", "s", "b")
    assert outbox.claim_next(conn, 10) is None


@pytest.mark.parametrize("_round", range(5))
def test_parallel_workers_respect_cap_and_never_double_claim(conn, _round):
    fill(conn)
    workers, cap = 12, 5
    barrier = threading.Barrier(workers)
    got, errors = [], []

    def work():
        try:
            with psycopg.connect(DSN, autocommit=True) as c:
                barrier.wait()
                while job := outbox.claim_next(c, cap):
                    got.append(job.id)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(got) == cap == len(set(got))


def test_suppression_blocks_queued_and_future(conn):
    fill(conn, 2)
    outbox.suppress(conn, " INFO@x1.example ", "STOP")
    job = outbox.claim_next(conn, 10)
    assert job and job.to_address == "info@x2.example"
    assert outbox.claim_next(conn, 10) is None
    assert outbox.enqueue_draft(conn, "c2", 1, "info@x1.example", "s", "b")
    oid = conn.execute("SELECT max(id) FROM outbox").fetchone()[0]
    assert outbox.approve(conn, oid) is False
    assert outbox.claim_next(conn, 10) is None


def test_suppression_applies_at_enqueue(conn):
    outbox.suppress(conn, "info@baru.example", "STOP")
    assert outbox.enqueue_draft(conn, "c9", 1, "info@baru.example", "s", "b")
    assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "blocked"


def test_suppression_is_per_channel(conn):
    outbox.suppress(conn, "info@x1.example", "STOP", channel="whatsapp")
    fill(conn, 1)
    assert outbox.claim_next(conn, 10) is not None


def test_finish_once_and_stuck_is_never_requeued(conn):
    fill(conn, 2)
    first = outbox.claim_next(conn, 10)
    assert outbox.finish(conn, first.id, "sent", "gm-1")
    assert not outbox.finish(conn, first.id, "failed")
    second = outbox.claim_next(conn, 10)
    conn.execute("UPDATE outbox SET claimed_at = now() - interval '1 hour' WHERE id = %s", (second.id,))
    assert outbox.expire_stuck(conn) == 1
    assert outbox.expire_stuck(conn) == 0
    assert conn.execute("SELECT status, attempts FROM outbox WHERE id = %s", (second.id,)).fetchone() == (
        "unknown",
        1,
    )
    assert outbox.claim_next(conn, 10) is None


def test_retry_failed_only(conn):
    fill(conn, 2)
    job = outbox.claim_next(conn, 10)
    assert outbox.finish(conn, job.id, "failed", error="550 mailbox unavailable")
    assert outbox.retry(conn, job.id)
    assert not outbox.retry(conn, job.id)
    assert conn.execute("SELECT error FROM outbox WHERE id = %s", (job.id,)).fetchone()[0] is None
    assert outbox.claim_next(conn, 10) is not None


def test_unknown_needs_explicit_flag(conn):
    fill(conn, 1)
    job = outbox.claim_next(conn, 10)
    assert outbox.finish(conn, job.id, "unknown", error="timeout")
    assert not outbox.retry(conn, job.id)
    assert outbox.retry(conn, job.id, include_unknown=True)


def test_purge_lead_cascades(conn):
    fill(conn, 1)
    conn.execute("DELETE FROM leads WHERE id = 1")
    assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


def test_opt_in_needs_note(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE leads SET wa_opt_in_at = now() WHERE id = 1")
