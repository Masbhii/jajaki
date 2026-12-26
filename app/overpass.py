"""OpenStreetMap Overpass API client with 7-day cache and 429/504 backoff."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from app.db import LeadInput
from app.leads import branch_counts, parse_overpass, size_bucket

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
USER_AGENT = "Jajaki/0.1 (+https://github.com/local/jajaki; B2B outreach research)"
CACHE_TTL_SECONDS = 7 * 24 * 3600
MAX_BBOX_AREA_DEG2 = 0.04  # ~20 km x 20 km near the equator

AREA_PRESETS: dict[str, tuple[float, float, float, float]] = {
    "bandung_braga": (-6.922, 107.605, -6.912, 107.615),
    "jakarta_scbd": (-6.232, 106.803, -6.220, 106.815),
    "surabaya_tunjungan": (-7.266, 112.734, -7.256, 112.744),
    "yogyakarta_malioboro": (-7.800, 110.360, -7.788, 110.370),
}

_TAG_PART = re.compile(r"^[a-z0-9_:-]{1,40}$")


class AreaTooLargeError(ValueError):
    pass


class InvalidQueryError(ValueError):
    pass


class UpstreamBusyError(RuntimeError):
    pass


def parse_area(area: str) -> tuple[float, float, float, float]:
    """Parse a preset name or 'south,west,north,east' bounding box."""
    clean = area.strip().lower()
    if clean in AREA_PRESETS:
        return AREA_PRESETS[clean]
    parts = [p.strip() for p in clean.split(",")]
    if len(parts) != 4:
        raise InvalidQueryError("Format area tidak valid. Gunakan preset atau 'south,west,north,east'.")
    try:
        south, west, north, east = (float(p) for p in parts)
    except ValueError as exc:
        raise InvalidQueryError("Koordinat area harus berupa angka.") from exc
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
        raise InvalidQueryError("Koordinat bounding box tidak valid.")
    bbox_area = (north - south) * (east - west)
    if bbox_area > MAX_BBOX_AREA_DEG2:
        raise AreaTooLargeError("Area pencarian terlalu luas. Perkecil bounding box agar ramah Overpass.")
    return south, west, north, east


def parse_category(category: str) -> tuple[str, str]:
    """Validate an OSM 'key=value' tag filter (e.g. 'amenity=cafe')."""
    if "=" not in category:
        raise InvalidQueryError("Kategori harus berformat 'key=value', misalnya 'amenity=cafe'.")
    key, value = (part.strip().lower() for part in category.split("=", 1))
    if not _TAG_PART.fullmatch(key) or not _TAG_PART.fullmatch(value):
        raise InvalidQueryError("Kategori mengandung karakter tidak valid.")
    return key, value


def build_query(bbox: tuple[float, float, float, float], key: str, value: str) -> str:
    south, west, north, east = bbox
    box = f"{south:.6f},{west:.6f},{north:.6f},{east:.6f}"
    return (
        f"[out:json][timeout:20];"
        f'(node["{key}"="{value}"]({box});way["{key}"="{value}"]({box}););'
        f"out center tags;"
    )


def _cache_path(cache_dir: Path, bbox: tuple[float, float, float, float], key: str, value: str) -> Path:
    digest = hashlib.sha256(f"{bbox}:{key}={value}".encode()).hexdigest()[:24]
    return cache_dir / f"overpass_{digest}.json"


def fetch_overpass(
    area: str,
    category: str,
    *,
    cache_dir: Path,
    client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
    max_retries: int = 3,
) -> dict[str, Any]:
    """Query Overpass API with 7-day local cache and backoff on 429/504."""
    bbox = parse_area(area)
    key, value = parse_category(category)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_file = _cache_path(cache_dir, bbox, key, value)

    if cached_file.exists():
        cached_doc = json.loads(cached_file.read_text(encoding="utf-8"))
        fetched_at = float(cached_doc.get("fetched_at", 0.0))
        if now_fn() - fetched_at < CACHE_TTL_SECONDS and "payload" in cached_doc:
            return cached_doc["payload"]

    query = build_query(bbox, key, value)
    owns_client = client is None
    http = client or httpx.Client(timeout=25.0)
    try:
        for attempt in range(max_retries):
            try:
                response = http.post(
                    OVERPASS_URL,
                    data={"data": query},
                    headers={"User-Agent": USER_AGENT},
                )
            except httpx.HTTPError as exc:
                if attempt + 1 < max_retries:
                    sleep_fn(float(2**attempt))
                    continue
                raise UpstreamBusyError("Server Overpass tidak dapat dihubungi saat ini.") from exc

            if response.status_code in {429, 504}:
                if attempt + 1 < max_retries:
                    sleep_fn(float(2**attempt))
                    continue
                raise UpstreamBusyError("Server Overpass sedang sibuk (429/504). Coba lagi nanti.")

            if response.status_code != 200:
                raise UpstreamBusyError(f"Overpass mengembalikan status {response.status_code}.")

            payload: dict[str, Any] = response.json()
            envelope = {"fetched_at": now_fn(), "payload": payload}
            cached_file.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
            return payload
    finally:
        if owns_client:
            http.close()

    raise UpstreamBusyError("Server Overpass tidak merespons.")


def overpass_to_lead_inputs(
    payload: dict[str, Any],
    *,
    category: str | None = None,
    default_city: str | None = None,
) -> list[LeadInput]:
    """Convert raw Overpass JSON into repository LeadInput items with size estimates."""
    parsed = parse_overpass(payload)
    counts = branch_counts(parsed)
    meta_by_ref: dict[str, dict[str, Any]] = {}
    for element in payload.get("elements", []):
        if "type" in element and "id" in element:
            meta_by_ref[f"{element['type']}/{element['id']}"] = element

    result: list[LeadInput] = []
    for lead in parsed:
        element = meta_by_ref.get(lead.source_ref, {})
        tags = element.get("tags") or {}
        center = element.get("center") or {}
        lat = element.get("lat", center.get("lat"))
        lon = element.get("lon", center.get("lon"))
        street = tags.get("addr:street", "").strip()
        housenumber = tags.get("addr:housenumber", "").strip()
        address = " ".join(p for p in (street, housenumber) if p) or tags.get("addr:full", "").strip() or None
        city = tags.get("addr:city", "").strip() or default_city
        brand_key = (lead.brand or lead.name).casefold()
        result.append(
            LeadInput(
                source="osm",
                source_ref=lead.source_ref,
                name=lead.name,
                category=category,
                address=address,
                city=city,
                lat=float(lat) if lat is not None else None,
                lon=float(lon) if lon is not None else None,
                website=lead.website,
                phone=lead.phone,
                email=lead.email,
                email_source="osm" if lead.email else None,
                size_bucket=size_bucket(counts[brand_key]),
            )
        )
    return result
