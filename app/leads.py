"""Parse Overpass (OpenStreetMap) JSON, CSV uploads, and estimate business size. No I/O."""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from app.contacts import extract_role_emails, normalize_email, normalize_phone_id

MAX_CSV_BYTES = 2 * 1024 * 1024  # 2 MB


@dataclass(frozen=True)
class Lead:
    source: str
    source_ref: str
    name: str
    website: str | None
    phone: str | None
    email: str | None
    brand: str | None
    alt_emails: tuple[str, ...] = ()


@dataclass(frozen=True)
class CsvLeadRow:
    source_ref: str
    name: str
    category: str | None
    address: str | None
    city: str | None
    website: str | None
    phone: str | None
    email: str | None


@dataclass(frozen=True)
class RejectedRow:
    row_number: int
    reason: str


@dataclass(frozen=True)
class CsvParseResult:
    rows: list[CsvLeadRow]
    rejected: list[RejectedRow]


_CSV_HEADER_ALIASES = {
    "name": "name",
    "nama": "name",
    "nama usaha": "name",
    "business": "name",
    "company": "name",
    "category": "category",
    "kategori": "category",
    "address": "address",
    "alamat": "address",
    "city": "city",
    "kota": "city",
    "website": "website",
    "web": "website",
    "situs": "website",
    "url": "website",
    "phone": "phone",
    "telepon": "phone",
    "telp": "phone",
    "hp": "phone",
    "whatsapp": "phone",
    "email": "email",
    "surel": "email",
}


def _clean(value: str) -> str:
    return " ".join(value.split())


def _first(tags: dict[str, str], *keys: str) -> str | None:
    for key in keys:
        value = _clean(tags.get(key, ""))
        if value:
            return value
    return None


def normalize_website(raw: str | None) -> str | None:
    """Repair the shapes actually found in OSM: missing scheme, protocol-relative, mailto."""
    if not raw:
        return None
    value = _clean(raw)
    if value.lower().startswith("mailto:"):
        return None
    if value.startswith("//"):
        value = "https:" + value
    elif not re.match(r"^https?://", value, re.IGNORECASE):
        value = "https://" + value
    host = urlsplit(value).hostname or ""
    if "." not in host or " " in host:
        return None
    return value


def parse_overpass(payload: dict[str, Any]) -> list[Lead]:
    leads: dict[str, Lead] = {}
    for element in payload.get("elements", []):
        tags = element.get("tags") or {}
        name = _first(tags, "name")
        if not name or "type" not in element or "id" not in element:
            continue
        ref = f"{element['type']}/{element['id']}"
        phone = _first(tags, "phone", "contact:phone", "contact:mobile")
        emails = extract_role_emails(_first(tags, "email", "contact:email") or "")
        leads[ref] = Lead(
            source="osm",
            source_ref=ref,
            name=name,
            website=normalize_website(_first(tags, "website", "contact:website")),
            phone=normalize_phone_id(phone) if phone else None,
            email=emails[0] if emails else None,
            brand=_first(tags, "brand", "operator"),
            alt_emails=tuple(emails[1:]),
        )
    return list(leads.values())


def size_bucket(branch_count: int, employees: int | None = None) -> str:
    """Heuristic only. Employee count (entered by the user) wins over branch count."""
    if employees is not None:
        return "kecil" if employees < 20 else "menengah" if employees < 100 else "besar"
    if branch_count >= 10:
        return "besar"
    if branch_count >= 3:
        return "menengah"
    return "belum diketahui"


def branch_counts(leads: list[Lead]) -> Counter[str]:
    """Branches per brand (fallback: name) inside one search area."""
    return Counter((lead.brand or lead.name).casefold() for lead in leads)


def _decode_csv(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252")


def _detect_delimiter(text: str) -> str:
    first_line = text.splitlines()[0] if text.splitlines() else ""
    return ";" if first_line.count(";") > first_line.count(",") else ","


def parse_csv_bytes(raw: bytes) -> CsvParseResult:
    """Parse an uploaded CSV (UTF-8/BOM/cp1252, comma or semicolon delimiter, <= 2 MB)."""
    if not raw or not raw.strip():
        raise ValueError("File CSV kosong.")
    if len(raw) > MAX_CSV_BYTES:
        raise ValueError("Ukuran file CSV melebihi batas 2 MB.")

    text = _decode_csv(raw)
    delimiter = _detect_delimiter(text)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        raise ValueError("Header CSV tidak ditemukan.")

    header_map: dict[str, str] = {}
    for col in reader.fieldnames:
        if col is None:
            continue
        canonical = _CSV_HEADER_ALIASES.get(_clean(col).lower())
        if canonical and canonical not in header_map.values():
            header_map[col] = canonical

    if "name" not in header_map.values():
        raise ValueError("Kolom wajib 'name' atau 'nama' tidak ditemukan pada CSV.")

    rows: list[CsvLeadRow] = []
    rejected: list[RejectedRow] = []
    for row_number, raw_row in enumerate(reader, start=2):
        mapped = {canonical: _clean(raw_row.get(orig) or "") for orig, canonical in header_map.items()}
        if not any(mapped.values()):
            continue

        name = mapped.get("name", "")
        if not name:
            rejected.append(RejectedRow(row_number=row_number, reason="Nama usaha kosong."))
            continue

        raw_email = mapped.get("email", "")
        email: str | None = None
        if raw_email:
            email = normalize_email(raw_email)
            if email is None:
                rejected.append(RejectedRow(row_number=row_number, reason="Format email tidak valid."))
                continue

        raw_phone = mapped.get("phone", "")
        phone: str | None = None
        if raw_phone:
            phone = normalize_phone_id(raw_phone)
            if phone is None:
                rejected.append(
                    RejectedRow(row_number=row_number, reason="Format nomor telepon Indonesia tidak valid.")
                )
                continue

        raw_website = mapped.get("website", "")
        website: str | None = None
        if raw_website:
            website = normalize_website(raw_website)
            if website is None:
                rejected.append(RejectedRow(row_number=row_number, reason="Format URL website tidak valid."))
                continue

        city = mapped.get("city") or None
        category = mapped.get("category") or None
        address = mapped.get("address") or None
        identity = "|".join([name.casefold(), (city or "").casefold(), email or phone or website or ""])
        source_ref = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]

        rows.append(
            CsvLeadRow(
                source_ref=source_ref,
                name=name,
                category=category,
                address=address,
                city=city,
                website=website,
                phone=phone,
                email=email,
            )
        )

    return CsvParseResult(rows=rows, rejected=rejected)


def escape_csv_cell(value: str | None) -> str:
    """Prevent spreadsheet formula injection by prefixing =, +, -, @, tab, or CR with '."""
    if value is None:
        return ""
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def export_leads_csv(rows: list[dict[str, str | None]]) -> str:
    """Serialize lead dicts to UTF-8 CSV with formula-escaped cells."""
    fieldnames = ["name", "source", "city", "email", "phone", "website", "size_bucket"]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for row in rows:
        writer.writerow({key: escape_csv_cell(row.get(key)) for key in fieldnames})
    return buf.getvalue()
