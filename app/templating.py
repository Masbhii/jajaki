"""Strict message templates: a missing value is an error, never an empty gap."""

from __future__ import annotations

import re
from string import Template

OPT_OUT_LINE = 'Jika tidak ingin dihubungi lagi, balas "STOP".'
MAX_SUBJECT = 120
MAX_BODY = 5000
_MONEY = re.compile(r"\$(?=\d)")


def _escape_money(template: str) -> str:
    """'Harga $5' must survive; only unescaped dollars are doubled."""
    return "$$".join(_MONEY.sub("$$", part) for part in template.split("$$"))


def _substitute(template: str, values: dict[str, str]) -> str:
    clean = {k: " ".join(v.split()) for k, v in values.items()}
    empty = sorted(k for k, v in clean.items() if not v)
    if empty:
        raise ValueError(f"Nilai kosong: {', '.join(empty)}")
    try:
        return Template(_escape_money(template)).substitute(clean)
    except KeyError as exc:
        raise ValueError(f"Variabel belum diisi: {exc.args[0]}") from exc
    except ValueError as exc:
        raise ValueError(f"Template rusak: {exc}") from exc


def render_subject(template: str, values: dict[str, str]) -> str:
    subject = " ".join(_substitute(template, values).split())
    if not subject:
        raise ValueError("Subjek kosong.")
    if len(subject) > MAX_SUBJECT:
        raise ValueError(f"Subjek melebihi {MAX_SUBJECT} karakter.")
    return subject


def render(template: str, values: dict[str, str]) -> str:
    body = _substitute(template, values).rstrip()
    if not body:
        raise ValueError("Badan pesan kosong.")
    out = body if OPT_OUT_LINE in body else f"{body}\n\n{OPT_OUT_LINE}"
    if len(out) > MAX_BODY:
        raise ValueError(f"Badan pesan melebihi {MAX_BODY} karakter.")
    return out
