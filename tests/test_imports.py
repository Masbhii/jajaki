"""Phase 4 tests: Overpass client (cache, backoff, real fixture), CSV import, and web endpoints."""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import apply_schema
from app.leads import MAX_CSV_BYTES, parse_csv_bytes
from app.overpass import (
    CACHE_TTL_SECONDS,
    AreaTooLargeError,
    UpstreamBusyError,
    fetch_overpass,
    overpass_to_lead_inputs,
    parse_area,
)
from app.web import create_app

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "overpass_sample.json"
DSN = os.environ.get("TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")


def test_real_overpass_fixture_parses_and_measures_coverage() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    items = overpass_to_lead_inputs(payload, category="amenity=cafe", default_city="Bandung")
    assert len(items) == 43
    assert sum(1 for item in items if item.website) == 1
    assert sum(1 for item in items if item.email) == 0
    assert sum(1 for item in items if item.phone) == 2


def test_overpass_area_too_large() -> None:
    with pytest.raises(AreaTooLargeError):
        parse_area("-7.5,107.0,-6.0,108.5")


def test_overpass_cache_hit_and_expiry(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert "Jajaki/" in request.headers["User-Agent"]
        return httpx.Response(200, json={"elements": []})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    now = 1_700_000_000.0
    first = fetch_overpass(
        "bandung_braga", "amenity=cafe", cache_dir=tmp_path, client=client, now_fn=lambda: now
    )
    second = fetch_overpass(
        "bandung_braga", "amenity=cafe", cache_dir=tmp_path, client=client, now_fn=lambda: now + 60
    )
    assert first == second == {"elements": []}
    assert calls == 1

    # After 7 days + 1 second, cache expires and refetches
    expired_time = now + CACHE_TTL_SECONDS + 1
    fetch_overpass(
        "bandung_braga",
        "amenity=cafe",
        cache_dir=tmp_path,
        client=client,
        now_fn=lambda: expired_time,
    )
    assert calls == 2


def test_overpass_backoff_on_429_and_504(tmp_path: Path) -> None:
    statuses = iter([429, 504, 504])
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(statuses))

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(UpstreamBusyError):
        fetch_overpass(
            "bandung_braga",
            "amenity=cafe",
            cache_dir=tmp_path,
            client=client,
            sleep_fn=sleeps.append,
            max_retries=3,
        )
    assert sleeps == [1.0, 2.0]


def test_csv_bom_semicolon_and_rejected_rows() -> None:
    csv_text = (
        "\ufeffNama;Email;Telepon;Website;Kota\n"
        "Kopi Braga;Info@KopiBraga.id;0812-3456-7890;kopibraga.id;Bandung\n"
        ";info@noname.id;081234567890;noname.id;Bandung\n"
        "Toko Bad Email;bukan-email;081234567890;;Jakarta\n"
        "Toko Bad Phone;sales@toko.id;+1 415 555 0100;;Jakarta\n"
        "Toko Bad Web;cs@toko.id;;mailto:cs@toko.id;Surabaya\n"
    )
    result = parse_csv_bytes(csv_text.encode("utf-8"))
    assert len(result.rows) == 1
    assert result.rows[0].name == "Kopi Braga"
    assert result.rows[0].email == "info@kopibraga.id"
    assert result.rows[0].phone == "+6281234567890"
    assert result.rows[0].website == "https://kopibraga.id"
    assert [r.row_number for r in result.rejected] == [3, 4, 5, 6]


def test_csv_windows_1252_and_size_limit() -> None:
    raw_cp1252 = "name,city\nCaf\xe9 Braga,Bandung\n".encode("cp1252")
    result = parse_csv_bytes(raw_cp1252)
    assert len(result.rows) == 1
    assert result.rows[0].name == "Café Braga"

    with pytest.raises(ValueError, match="2 MB"):
        parse_csv_bytes(b"a" * (MAX_CSV_BYTES + 1))


@requires_db
def test_import_endpoints_and_leads_page(tmp_path: Path) -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        apply_schema(conn)

    fixture_payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

    def fake_fetcher(area: str, category: str) -> dict:
        if area == "too_big":
            raise AreaTooLargeError("Area terlalu luas.")
        if area == "busy":
            raise UpstreamBusyError("Overpass sibuk.")
        return fixture_payload

    app = create_app(
        Settings(database_url=DSN, cache_dir=tmp_path, enforce_csrf=False),
        overpass_fetcher=fake_fetcher,
    )
    client = TestClient(app)

    # Error mapping
    assert (
        client.post("/imports/osm", data={"area": "too_big", "category": "amenity=cafe"}).json()["error"][
            "code"
        ]
        == "AREA_TOO_LARGE"
    )
    assert (
        client.post("/imports/osm", data={"area": "busy", "category": "amenity=cafe"}).json()["error"]["code"]
        == "UPSTREAM_BUSY"
    )

    # Real fixture import + idempotent re-import
    r1 = client.post("/imports/osm", data={"area": "bandung_braga", "category": "amenity=cafe"})
    assert r1.status_code == 200
    assert r1.json()["inserted"] == 43
    assert r1.json()["attribution"] == "© OpenStreetMap contributors"

    r2 = client.post("/imports/osm", data={"area": "bandung_braga", "category": "amenity=cafe"})
    assert r2.status_code == 200
    assert r2.json()["inserted"] == 0
    assert r2.json()["updated"] == 43

    # CSV import + re-import + oversized rejection
    csv_bytes = "\ufeffnama;email;kota\nWarung Satu;info@warungsatu.id;Bandung\n;bad@x.id;Bandung\n".encode()
    c1 = client.post("/imports/csv", files={"file": ("leads.csv", csv_bytes, "text/csv")})
    assert c1.status_code == 200
    assert c1.json()["inserted"] == 1
    assert len(c1.json()["rejected"]) == 1

    c2 = client.post("/imports/csv", files={"file": ("leads.csv", csv_bytes, "text/csv")})
    assert c2.status_code == 200
    assert c2.json()["inserted"] == 0
    assert c2.json()["updated"] == 1

    too_big = client.post(
        "/imports/csv",
        files={"file": ("huge.csv", b"x" * (MAX_CSV_BYTES + 1), "text/csv")},
    )
    assert too_big.status_code == 400
    assert too_big.json()["error"]["code"] == "FILE_INVALID"

    # GET /leads HTML includes ODbL attribution and scale estimate label
    html_resp = client.get("/leads")
    assert html_resp.status_code == 200
    assert "OpenStreetMap contributors" in html_resp.text
    assert "(perkiraan)" in html_resp.text

    # GET /leads JSON + bad cursor
    json_resp = client.get("/leads?size=10", headers={"Accept": "application/json"})
    assert json_resp.status_code == 200
    body = json_resp.json()
    assert len(body["items"]) == 10
    assert body["next_cursor"] is not None

    bad_cursor = client.get("/leads?after=notanumber")
    assert bad_cursor.status_code == 400
    assert bad_cursor.json()["error"]["code"] == "BAD_CURSOR"
