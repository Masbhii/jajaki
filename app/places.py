"""Google Places API (New) client with minimal field mask and fetched_at tracking (D2)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx

from app.contacts import normalize_phone_id
from app.db import LeadInput
from app.leads import normalize_website

PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"
SEARCH_FIELD_MASK = (
    "places.id,places.displayName,places.formattedAddress,"
    "places.location,places.websiteUri,places.internationalPhoneNumber,places.primaryType"
)
DETAILS_FIELD_MASK = (
    "id,displayName,formattedAddress,location,websiteUri,internationalPhoneNumber,primaryType"
)


class PlacesDeniedError(PermissionError):
    """API key missing, restricted, or rejected by Google Places."""


class PlacesQuotaExceededError(RuntimeError):
    """Local daily quota or upstream Places quota exceeded."""


def _place_to_lead_input(place: dict[str, Any], *, fetched_at: datetime) -> LeadInput | None:
    place_id = str(place.get("id") or "").strip()
    display = place.get("displayName") or {}
    name = " ".join(str(display.get("text") or "").split())
    if not place_id or not name:
        return None
    location = place.get("location") or {}
    lat = location.get("latitude")
    lon = location.get("longitude")
    raw_phone = str(place.get("internationalPhoneNumber") or "").strip()
    return LeadInput(
        source="places",
        source_ref=place_id,
        name=name,
        category=str(place.get("primaryType") or "").strip() or None,
        address=str(place.get("formattedAddress") or "").strip() or None,
        lat=float(lat) if lat is not None else None,
        lon=float(lon) if lon is not None else None,
        website=normalize_website(str(place.get("websiteUri") or "").strip() or None),
        phone=normalize_phone_id(raw_phone) if raw_phone else None,
        fetched_at=fetched_at,
    )


def search_places(
    query: str,
    *,
    api_key: str,
    max_results: int = 20,
    client: httpx.Client | None = None,
    timeout: float = 15.0,
) -> list[LeadInput]:
    """Query Google Places Text Search (New) with a minimal field mask."""
    clean_query = " ".join(query.split())
    if not clean_query:
        raise ValueError("Kata kunci pencarian Places wajib diisi.")
    if not api_key.strip():
        raise PlacesDeniedError("GOOGLE_PLACES_API_KEY belum dikonfigurasi.")

    owns_client = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        response = http.post(
            PLACES_SEARCH_URL,
            headers={
                "X-Goog-Api-Key": api_key.strip(),
                "X-Goog-FieldMask": SEARCH_FIELD_MASK,
                "Content-Type": "application/json",
            },
            json={"textQuery": clean_query, "maxResultCount": min(max(max_results, 1), 20)},
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise PlacesQuotaExceededError(f"Gagal menghubungi Google Places API: {exc}") from exc
    finally:
        if owns_client:
            http.close()

    if response.status_code in {401, 403}:
        raise PlacesDeniedError("Akses Google Places API ditolak (401/403).")
    if response.status_code == 429:
        raise PlacesQuotaExceededError("Kuota Google Places API terlampaui (429).")
    if response.status_code != 200:
        raise PlacesDeniedError(f"Google Places API mengembalikan status HTTP {response.status_code}.")

    now = datetime.now(UTC)
    payload = response.json()
    items: list[LeadInput] = []
    for place in payload.get("places") or []:
        if not isinstance(place, dict):
            continue
        lead = _place_to_lead_input(place, fetched_at=now)
        if lead is not None:
            items.append(lead)
    return items


def fetch_place_details(
    place_id: str,
    *,
    api_key: str,
    client: httpx.Client | None = None,
    timeout: float = 15.0,
) -> LeadInput:
    """Refresh a single stored place_id via Place Details (New) API (D2)."""
    clean_id = place_id.strip()
    if not clean_id:
        raise ValueError("place_id tidak valid.")
    if not api_key.strip():
        raise PlacesDeniedError("GOOGLE_PLACES_API_KEY belum dikonfigurasi.")

    owns_client = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        response = http.get(
            PLACES_DETAILS_URL.format(place_id=clean_id),
            headers={
                "X-Goog-Api-Key": api_key.strip(),
                "X-Goog-FieldMask": DETAILS_FIELD_MASK,
            },
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise PlacesQuotaExceededError(f"Gagal menyegarkan data Places: {exc}") from exc
    finally:
        if owns_client:
            http.close()

    if response.status_code in {401, 403}:
        raise PlacesDeniedError("Akses Google Places API ditolak (401/403).")
    if response.status_code == 429:
        raise PlacesQuotaExceededError("Kuota Google Places API terlampaui (429).")
    if response.status_code != 200:
        raise PlacesDeniedError(f"Google Places API mengembalikan status HTTP {response.status_code}.")

    lead = _place_to_lead_input(response.json(), fetched_at=datetime.now(UTC))
    if lead is None:
        raise PlacesDeniedError("Respons Place Details tidak lengkap.")
    return lead
