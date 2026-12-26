"""Pure contact normalization. No I/O."""

from __future__ import annotations

import re
from urllib.parse import quote

ROLE_LOCALPARTS = frozenset(
    {
        "admin",
        "business",
        "contact",
        "cs",
        "halo",
        "hello",
        "hi",
        "hr",
        "info",
        "kontak",
        "marketing",
        "office",
        "partnership",
        "recruitment",
        "sales",
        "support",
    }
)
_EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,24}(?![A-Za-z0-9-])"
)
_FILE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".css", ".js")
_EXT = re.compile(r"\s*(?:ext\.?|extn\.?|x|#)\s*\d{1,6}\s*$", re.IGNORECASE)
_AT = re.compile(r"\s*(?:\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\}|\s+at\s+)\s*", re.IGNORECASE)
_DOT = re.compile(r"\s*(?:\[\s*dot\s*\]|\(\s*dot\s*\))\s*", re.IGNORECASE)
_MAX_WA_TEXT = 1000


def normalize_phone_id(raw: str) -> str | None:
    """Return an Indonesian number as +62..., or None if it cannot be trusted."""
    first = re.split(r"[;,/|]", raw.strip(), maxsplit=1)[0]
    first = _EXT.sub("", first)
    if re.search(r"[A-Za-z]", first):
        return None
    international = first.lstrip().startswith("+")
    digits = re.sub(r"\D", "", first)
    if digits.startswith("62"):
        national = digits[2:]
    elif international:
        return None
    elif digits.startswith("0"):
        national = digits[1:]
    else:
        return None
    national = national.removeprefix("0")
    if not 8 <= len(national) <= 12:
        return None
    return "+62" + national


def is_mobile_id(e164: str) -> bool:
    """Indonesian mobile numbers start with +628. Landlines do not."""
    return e164.startswith("+628")


def _local_part(email: str) -> str:
    return email.split("@", 1)[0].lower().split("+", 1)[0]


def is_role_address(email: str) -> bool:
    """True for shared inboxes (info@, sales@, info.jkt@); personal-looking ones are False."""
    local = _local_part(email)
    return local in ROLE_LOCALPARTS or local.split(".", 1)[0] in ROLE_LOCALPARTS


def normalize_email(raw: str) -> str | None:
    value = raw.strip().strip(".,;:<>()").lower()
    return value if _EMAIL.fullmatch(value) else None


def _deobfuscate(text: str) -> str:
    return _DOT.sub(".", _AT.sub("@", text))


def extract_role_emails(text: str) -> list[str]:
    """Unique shared-inbox addresses, in order of appearance. Handles (at)/(dot) obfuscation."""
    found: dict[str, None] = {}
    for chunk in (text, _deobfuscate(text)):
        for match in _EMAIL.finditer(chunk):
            email = match.group(0).lower()
            if not email.endswith(_FILE_SUFFIXES) and is_role_address(email):
                found[email] = None
    return list(found)


def wa_link(e164: str, message: str, *, opted_in: bool = True) -> str:
    """Click-to-chat link. A human still presses send."""
    if not opted_in:
        raise PermissionError("Kontak belum memberi persetujuan untuk dihubungi via WhatsApp.")
    if not is_mobile_id(e164):
        raise ValueError("Nomor bukan nomor seluler.")
    text = " ".join(message.split())
    if not text:
        raise ValueError("Pesan kosong.")
    if len(text) > _MAX_WA_TEXT:
        raise ValueError(f"Pesan melebihi {_MAX_WA_TEXT} karakter.")
    return f"https://wa.me/{e164[1:]}?text={quote(text, safe='')}"
