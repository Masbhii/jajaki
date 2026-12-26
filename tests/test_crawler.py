"""Phase 6 tests: SSRF-safe website crawler and /leads/{id}/enrich endpoint."""

from __future__ import annotations

import os
from collections.abc import Iterator

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.crawler import CrawlResult, FetchFailedError, crawl_website
from app.db import LeadInput, apply_schema, get_lead, upsert_lead
from app.netguard import BlockedURL
from app.web import create_app

DSN = os.environ.get("TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL belum diisi")


def _public_resolver(host: str) -> list[str]:
    if host in {"127.0.0.1", "localhost"}:
        return ["127.0.0.1"]
    return ["93.184.216.34"]


class _HugeBodyStream(httpx.SyncByteStream):
    """Yields 10 MB of HTML in 256 KB chunks to test streaming size guard."""

    def __iter__(self) -> Iterator[bytes]:
        chunk = b"a" * (256 * 1024)
        for _ in range(40):  # 10 MB total
            yield chunk


def test_crawler_rejects_redirect_to_loopback() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(BlockedURL):
        crawl_website(
            "https://target.example/", resolve=_public_resolver, client=client, sleep_fn=lambda _: None
        )


def test_crawler_rejects_redirect_loop() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if request.url.path == "/":
            return httpx.Response(302, headers={"Location": "/a"})
        return httpx.Response(302, headers={"Location": "/"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(FetchFailedError, match="redirect berputar"):
        crawl_website(
            "https://loop.example/", resolve=_public_resolver, client=client, sleep_fn=lambda _: None
        )


def test_crawler_rejects_10mb_body_stream() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            stream=_HugeBodyStream(),
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(FetchFailedError, match="1 MB"):
        crawl_website(
            "https://huge.example/", resolve=_public_resolver, client=client, sleep_fn=lambda _: None
        )


def test_crawler_rejects_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        raise httpx.ReadTimeout("timed out", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(FetchFailedError, match="Waktu tunggu"):
        crawl_website(
            "https://slow.example/", resolve=_public_resolver, client=client, sleep_fn=lambda _: None
        )


def test_crawler_rejects_non_html() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers={"Content-Type": "application/pdf"}, content=b"%PDF-1.7")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(FetchFailedError, match="bukan HTML"):
        crawl_website(
            "https://doc.example/", resolve=_public_resolver, client=client, sleep_fn=lambda _: None
        )


def test_crawler_handles_invalid_tls_cert_as_fetch_failed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        raise httpx.ConnectError("CERTIFICATE_VERIFY_FAILED", request=request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(FetchFailedError, match="CERTIFICATE_VERIFY_FAILED"):
        crawl_website(
            "https://badcert.example/", resolve=_public_resolver, client=client, sleep_fn=lambda _: None
        )


def test_crawler_pins_ip_keeps_host_and_sni_and_follows_contact_page() -> None:
    seen_requests: list[httpx.Request] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200, headers={"Content-Type": "text/plain"}, text="User-agent: *\nAllow: /\n"
            )
        if request.url.path == "/":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=bogus-charset"},
                text=(
                    '<html><body><a href="/kontak">Hubungi Kami</a>'
                    "<script>info@ignored.example</script></body></html>"
                ),
            )
        if request.url.path == "/kontak":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                text="<p>Email: budi@usaha.id atau Sales@Usaha.id</p>",
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = crawl_website(
        "https://usaha.id/",
        resolve=_public_resolver,
        client=client,
        sleep_fn=sleeps.append,
    )
    assert result.emails == ["sales@usaha.id"]
    assert result.pages_fetched == 2
    assert sleeps == [1.0]
    # Verify anti-DNS-rebinding IP pinning, Host header, and SNI extension
    for req in seen_requests:
        assert req.url.host == "93.184.216.34"
        assert req.headers["Host"] == "usaha.id"
        assert req.extensions.get("sni_hostname") == b"usaha.id"


def test_crawler_respects_robots_disallow() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/plain"},
                text="User-agent: *\nDisallow: /\n",
            )
        raise AssertionError("Homepage should not be fetched when disallowed by robots.txt")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    result = crawl_website("https://no-crawl.example/", resolve=_public_resolver, client=client)
    assert result == CrawlResult(emails=[], pages_fetched=0, blocked_by_robots=True)


@requires_db
def test_enrich_endpoint_persists_email_and_maps_errors() -> None:
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS events, outbox, campaigns, suppressions, leads")
        apply_schema(conn)
        ok_id, _ = upsert_lead(
            conn,
            LeadInput(source="manual", source_ref="e-1", name="PT Bagus", website="https://bagus.id"),
        )
        blocked_id, _ = upsert_lead(
            conn,
            LeadInput(source="manual", source_ref="e-2", name="PT Lokal", website="http://127.0.0.1"),
        )
        noweb_id, _ = upsert_lead(
            conn,
            LeadInput(source="manual", source_ref="e-3", name="PT Tanpa Web"),
        )

    def fake_crawler(url: str) -> CrawlResult:
        if "127.0.0.1" in url:
            raise BlockedURL("Alamat non-publik diblokir.")
        return CrawlResult(emails=["info@bagus.id", "sales@bagus.id"], pages_fetched=2)

    client = TestClient(
        create_app(Settings(database_url=DSN, enforce_csrf=False), website_crawler=fake_crawler)
    )

    ok_resp = client.post(f"/leads/{ok_id}/enrich")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["email"] == "info@bagus.id"

    with psycopg.connect(DSN, autocommit=True) as conn:
        lead = get_lead(conn, ok_id)
        assert lead is not None
        assert lead.email == "info@bagus.id"
        assert lead.email_source == "scrape"
        events = conn.execute("SELECT kind FROM events WHERE lead_id = %s", (ok_id,)).fetchall()
        assert events == [("enrich",)]

    blocked_resp = client.post(f"/leads/{blocked_id}/enrich")
    assert blocked_resp.status_code == 400
    assert blocked_resp.json()["error"]["code"] == "URL_BLOCKED"

    noweb_resp = client.post(f"/leads/{noweb_id}/enrich")
    assert noweb_resp.status_code == 400
    assert noweb_resp.json()["error"]["code"] == "FETCH_FAILED"
