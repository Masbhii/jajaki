"""Two-step follow-up sequence generator (D17): day 4 and day 11 for unreplied sent messages."""

from __future__ import annotations

import psycopg

from app import outbox
from app.templating import render as render_body
from app.templating import render_subject

FOLLOWUP_SCHEDULE_DAYS: dict[int, int] = {
    1: 4,
    2: 11,
}


def enqueue_due_followups(
    conn: psycopg.Connection,
    *,
    base_campaign: str,
    step: int,
    subject_template: str,
    body_template: str,
) -> int:
    """Enqueue follow-up drafts (step 1 after 4d, step 2 after 11d) for unreplied, non-suppressed leads."""
    if step not in FOLLOWUP_SCHEDULE_DAYS:
        raise ValueError("Langkah follow-up hanya mendukung 1 (4 hari) atau 2 (11 hari).")

    days = FOLLOWUP_SCHEDULE_DAYS[step]
    followup_campaign = f"{base_campaign} [FU-{step}]"

    rows = conn.execute(
        """
        SELECT o.lead_id, o.to_address, l.name, COALESCE(l.city, 'Indonesia')
        FROM outbox o
        JOIN leads l ON l.id = o.lead_id
        WHERE o.campaign = %(base)s
          AND o.status = 'sent'
          AND o.replied_at IS NULL
          AND o.sent_at <= clock_timestamp() - make_interval(days => %(days)s)
          AND l.deleted_at IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM suppressions s
              WHERE s.address = o.to_address AND s.channel = 'email'
          )
        ORDER BY o.id ASC
        """,
        {"base": base_campaign, "days": days},
    ).fetchall()

    created = 0
    for lead_id, to_address, name, city in rows:
        values = {"nama": name, "kota": city}
        subject = render_subject(subject_template, values)
        body = render_body(body_template, values)
        if outbox.enqueue_draft(conn, followup_campaign, lead_id, to_address, subject, body):
            created += 1
    return created
