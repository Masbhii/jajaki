"""Open-tracking pixel (1x1 GIF) and IMAP auto-STOP / bounce handler."""

from __future__ import annotations

import email
import hashlib
import hmac
import imaplib
import re
from collections.abc import Iterable
from dataclasses import dataclass

import psycopg

from app import outbox
from app.contacts import normalize_email

# Valid 1x1 transparent GIF89a (43 bytes)
GIF_1X1 = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
    b"\x00\x02\x02D\x01\x00;"
)

_STOP_RE = re.compile(r"\bstop\b", re.IGNORECASE)
_BOUNCE_SENDER_RE = re.compile(r"(mailer-daemon|postmaster)", re.IGNORECASE)
_BOUNCE_BODY_RE = re.compile(
    r"(550\s|5\.1\.1|delivery status notification|undeliverable|address not found|user unknown)",
    re.IGNORECASE,
)
_EMAIL_IN_BODY_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")


@dataclass(frozen=True)
class InboundMessage:
    from_address: str
    subject: str
    body: str


@dataclass(frozen=True)
class ImapProcessSummary:
    stopped: int
    bounced: int
    replied: int


def make_tracking_token(outbox_id: int, secret: str) -> str:
    msg = str(outbox_id).encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:24]
    return f"{outbox_id}.{sig}"


def parse_tracking_token(token: str, secret: str) -> int | None:
    if "." not in token:
        return None
    raw_id, sig = token.split(".", 1)
    if not raw_id.isdigit():
        return None
    outbox_id = int(raw_id)
    expected = make_tracking_token(outbox_id, secret).split(".", 1)[1]
    if not hmac.compare_digest(sig, expected):
        return None
    return outbox_id


def record_open(conn: psycopg.Connection, outbox_id: int) -> bool:
    """Set opened_at once; subsequent pixel loads do not overwrite or duplicate events."""
    with conn.transaction():
        cur = conn.execute(
            "UPDATE outbox SET opened_at = clock_timestamp() WHERE id = %s AND opened_at IS NULL",
            (outbox_id,),
        )
        if cur.rowcount == 1:
            conn.execute(
                "INSERT INTO events (outbox_id, kind, detail) VALUES (%s, 'opened', 'pixel')",
                (outbox_id,),
            )
            return True
    return False


def _mark_replied(conn: psycopg.Connection, address: str) -> int:
    with conn.transaction():
        cur = conn.execute(
            "UPDATE outbox SET replied_at = COALESCE(replied_at, clock_timestamp()) "
            "WHERE to_address = %s AND status = 'sent' AND replied_at IS NULL",
            (address,),
        )
    return cur.rowcount


def process_inbound_messages(
    conn: psycopg.Connection,
    messages: Iterable[InboundMessage],
) -> ImapProcessSummary:
    """Process inbound replies: suppress on STOP or bounce, and mark replied_at."""
    stopped = 0
    bounced = 0
    replied = 0

    for msg in messages:
        sender = normalize_email(msg.from_address)
        combined = f"{msg.subject}\n{msg.body}"

        if _BOUNCE_SENDER_RE.search(msg.from_address) or _BOUNCE_BODY_RE.search(combined):
            candidates = {m.group(0).lower() for m in _EMAIL_IN_BODY_RE.finditer(msg.body)}
            for candidate in sorted(candidates):
                if _BOUNCE_SENDER_RE.search(candidate):
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM outbox WHERE to_address = %s LIMIT 1",
                    (candidate,),
                ).fetchone()
                if exists:
                    outbox.suppress(conn, candidate, "bounce", channel="email")
                    bounced += 1
            continue

        if sender is None:
            continue

        if _STOP_RE.search(combined):
            outbox.suppress(conn, sender, "STOP via IMAP", channel="email")
            _mark_replied(conn, sender)
            stopped += 1
        elif _mark_replied(conn, sender) > 0:
            replied += 1

    return ImapProcessSummary(stopped=stopped, bounced=bounced, replied=replied)


def poll_imap_inbox(
    conn: psycopg.Connection,
    *,
    host: str,
    username: str,
    password: str,
    port: int = 993,
) -> ImapProcessSummary:
    """Poll UNSEEN messages over IMAP SSL and process STOP/bounce/replies."""
    messages: list[InboundMessage] = []
    with imaplib.IMAP4_SSL(host, port) as client:
        client.login(username, password)
        client.select("INBOX")
        status, data = client.search(None, "UNSEEN")
        if status == "OK" and data and data[0]:
            for msg_id in data[0].split():
                fetch_status, parts = client.fetch(msg_id, "(RFC822)")
                if fetch_status != "OK" or not parts:
                    continue
                raw_bytes = parts[0][1] if isinstance(parts[0], tuple) else b""
                if not isinstance(raw_bytes, bytes):
                    continue
                parsed = email.message_from_bytes(raw_bytes)
                from_addr = str(parsed.get("From", ""))
                subject = str(parsed.get("Subject", ""))
                body_text = ""
                if parsed.is_multipart():
                    for part in parsed.walk():
                        if part.get_content_type() == "text/plain":
                            payload = part.get_payload(decode=True)
                            if isinstance(payload, bytes):
                                body_text += payload.decode("utf-8", errors="replace")
                else:
                    payload = parsed.get_payload(decode=True)
                    if isinstance(payload, bytes):
                        body_text = payload.decode("utf-8", errors="replace")
                messages.append(InboundMessage(from_address=from_addr, subject=subject, body=body_text))
    return process_inbound_messages(conn, messages)
