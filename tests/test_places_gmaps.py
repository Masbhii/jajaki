"""Phase 5 tests: Google Places API (dedup, refresh, quota) and resilient Maps scraper."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import LeadInput, apply_schema, get_lead
from app.gmaps import ScrapeEmptyError, parse_gmaps_cards, scrape_gmaps_page
from app.places import (
    SEARCH_FIELD_MASK,
    PlacesDeniedError,
    PlacesQuotaExceededError,
    search_places,
)
from app.web import create_app

DSN = os.environ.get("TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")


def test_search_places_field_mask_and_error_mapping() -> None:
    def handler_ok(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Goog-FieldMask"] == SEARCH_FIELD_MASK
        assert request.headers["X-Goog-Api-Key"] == "secret-key"
        return httpx.Response(
            200,
            json={
                "places": [
                    {
                        "id": "ChIJ-abc-123",
                        "displayName": {"text": "Kopi Braga"},
                        "formattedAddress": "Jl. Braga No. 1, Bandung",
                        "location": {"latitude": -6.9175, "longitude": 107.6095},
                        "websiteUri": "https://kopibraga.id",
                        "internationalPhoneNumber": "+62 812-3456-7890",
                        "primaryType": "cafe",
                    }
                ]
            },
        )

    leads = search_places(
        "kafe braga",
        api_key="secret-key",
        client=httpx.Client(transport=httpx.MockTransport(handler_ok)),
    )
    assert len(leads) == 1
    assert leads[0].source == "places"
    assert leads[0].source_ref == "ChIJ-abc-123"
    assert leads[0].phone == "+6281234567890"
    assert leads[0].fetched_at is not None

    with pytest.raises(PlacesDeniedError):
        search_places("kafe", api_key="")

    denied_client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(403)))
    with pytest.raises(PlacesDeniedError):
        search_places("kafe", api_key="k", client=denied_client)

    quota_client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(429)))
    with pytest.raises(PlacesQuotaExceededError):
        search_places("kafe", api_key="k", client=quota_client)


def test_gmaps_scraper_survives_broken_card_and_delays() -> None:
    raw_cards = [
        {"name": "Bengkel Maju", "href": "/maps/place/1", "phone": "0812-1111-2222", "website": "maju.id"},
        None,  # broken non-dict card
        {"name": "   ", "href": "/maps/place/2"},  # missing name
        {"name": "Bengkel Jaya", "href": "/maps/place/3", "phone": "bukan-nomor", "website": "mailto:x@y.z"},
    ]
    parsed = parse_gmaps_cards(raw_cards)  # type: ignore[arg-type]
    assert [p.name for p in parsed] == ["Bengkel Maju", "Bengkel Jaya"]
    assert parsed[0].phone == "+6281211112222"
    assert parsed[0].website == "https://maju.id"
    assert parsed[1].phone is None
    assert parsed[1].website is None

    sleeps: list[float] = []
    scraped = scrape_gmaps_page(
        "bengkel depok",
        sleep_fn=sleeps.append,
        rand_fn=lambda lo, hi: 5.0,
        card_extractor=lambda _q: raw_cards,  # type: ignore[return-value]
    )
    assert len(scraped) == 2
    assert sleeps == [5.0]

    with pytest.raises(ScrapeEmptyError):
        scrape_gmaps_page("kosong", sleep_fn=lambda _: None, card_extractor=lambda _q: [])


@requires_db
def test_places_dedup_refresh_quota_and_gmaps_endpoints() -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        apply_schema(conn)

    old_time = datetime.now(UTC) - timedelta(days=20)
    place_item = LeadInput(
        source="places",
        source_ref="ChIJ-same-id",
        name="Kedai Lama",
        address="Alamat Lama",
        website="https://kedai.id",
        fetched_at=old_time,
    )
    refreshed_item = LeadInput(
        source="places",
        source_ref="ChIJ-same-id",
        name="Kedai Lama",
        address="Alamat Baru",
        website="https://kedai.id",
        fetched_at=datetime.now(UTC),
    )

    def fake_gmaps(query: str) -> list[LeadInput]:
        if query == "empty":
            raise ScrapeEmptyError("Kosong.")
        return [LeadInput(source="gmaps", source_ref="gm-1", name="Toko Maps", fetched_at=datetime.now(UTC))]

    app = create_app(
        Settings(database_url=DSN, enforce_csrf=False, places_daily_quota=3),
        places_searcher=lambda _q: [place_item],
        places_refresher=lambda _pid: refreshed_item,
        gmaps_scraper=fake_gmaps,
    )
    client = TestClient(app)

    # First import inserts 1 row
    r1 = client.post("/imports/places", data={"query": "kedai bandung"})
    assert r1.status_code == 200
    assert r1.json()["inserted"] == 1
    assert r1.json()["attribution"] == "Powered by Google"

    # Re-importing the exact same place_id does NOT add a row
    r2 = client.post("/imports/places", data={"query": "kedai bandung"})
    assert r2.status_code == 200
    assert r2.json()["inserted"] == 0
    assert r2.json()["updated"] == 1

    with psycopg.connect(DSN, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM leads WHERE source = 'places'").fetchone()[0] == 1
        lead_id = conn.execute("SELECT id FROM leads WHERE source_ref = 'ChIJ-same-id'").fetchone()[0]
        before = get_lead(conn, lead_id)
        assert before is not None and before.fetched_at is not None

    # Manual "Segarkan" updates fetched_at and address
    ref = client.post(f"/leads/{lead_id}/refresh")
    assert ref.status_code == 200
    with psycopg.connect(DSN, autocommit=True) as conn:
        after = get_lead(conn, lead_id)
        assert after is not None and after.fetched_at is not None
        assert after.fetched_at > before.fetched_at
        assert after.address == "Alamat Baru"

    # 4th Places call exceeds places_daily_quota=3
    over = client.post("/imports/places", data={"query": "kedai lagi"})
    assert over.status_code == 429
    assert over.json()["error"]["code"] == "QUOTA_EXCEEDED"

    # Maps scraper endpoint + SCRAPE_EMPTY
    gm_ok = client.post("/imports/gmaps", data={"query": "bengkel"})
    assert gm_ok.status_code == 200
    assert gm_ok.json()["inserted"] == 1

    gm_empty = client.post("/imports/gmaps", data={"query": "empty"})
    assert gm_empty.status_code == 404
    assert gm_empty.json()["error"]["code"] == "SCRAPE_EMPTY"
