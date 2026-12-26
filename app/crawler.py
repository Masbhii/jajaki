"""SSRF-safe website crawler for extracting shared/role business emails."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.contacts import extract_role_emails
from app.netguard import BlockedURL, Resolver, check_url, pinned_request, system_resolver

USER_AGENT = "JajakiBot/0.1 (+https://github.com/local/jajaki)"
REQUEST_TIMEOUT_SECONDS = 10.0
MAX_BODY_BYTES = 1_048_576  # 1 MB per page
MAX_PAGES_PER_SITE = 3
MAX_REDIRECTS = 5
PER_HOST_DELAY_SECONDS = 1.0

_CONTACT_PATHS = ("/kontak", "/contact", "/about")
_HREF_RE = re.compile(r"""href\s*=\s*["']([^"'#]+)["']""", re.IGNORECASE)
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_ALLOWED_CONTENT_TYPES = ("text/html", "application/xhtml+xml")


class FetchFailedError(RuntimeError):
    """Raised when fetching a website fails due to network, size, timeout, or content type."""


@dataclass(frozen=True)
class CrawlResult:
    emails: list[str]
    pages_fetched: int
    blocked_by_robots: bool = False


def _is_html_content_type(content_type: str) -> bool:
    mime = content_type.split(";", 1)[0].strip().lower()
    return mime in _ALLOWED_CONTENT_TYPES


def _decode_html(raw: bytes, content_type: str) -> str:
    match = re.search(r"charset\s*=\s*([A-Za-z0-9._-]+)", content_type, re.IGNORECASE)
    if match:
        try:
            return raw.decode(match.group(1), errors="replace")
        except LookupError:
            pass
    return raw.decode("utf-8", errors="replace")


def _fetch_one(
    client: httpx.Client,
    url: str,
    *,
    resolve: Resolver,
    require_html: bool,
    timeout: float,
) -> tuple[str, str]:
    """Fetch a single URL with manual redirect validation and strict 1 MB body cap."""
    current = url
    visited: set[str] = set()

    for _ in range(MAX_REDIRECTS + 1):
        if current in visited:
            raise FetchFailedError("Terjadi redirect berputar pada website.")
        visited.add(current)

        rewritten, host_headers = pinned_request(current, resolve=resolve)
        host = urlsplit(current).hostname or ""
        headers = {
            **host_headers,
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
        }
        extensions = {"sni_hostname": host.encode("ascii")} if current.startswith("https://") else {}

        try:
            with client.stream(
                "GET",
                rewritten,
                headers=headers,
                extensions=extensions,
                follow_redirects=False,
                timeout=timeout,
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise FetchFailedError("Respons redirect tidak memiliki header Location.")
                    current = urljoin(current, location)
                    continue

                if response.status_code >= 400:
                    raise FetchFailedError(f"Website mengembalikan status HTTP {response.status_code}.")

                content_type = response.headers.get("content-type", "")
                if require_html and not _is_html_content_type(content_type):
                    raise FetchFailedError("Konten website bukan HTML.")

                content_length = response.headers.get("content-length")
                if content_length and content_length.isdigit() and int(content_length) > MAX_BODY_BYTES:
                    raise FetchFailedError("Ukuran halaman melebihi batas 1 MB.")

                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > MAX_BODY_BYTES:
                        raise FetchFailedError("Ukuran halaman melebihi batas 1 MB.")
                    chunks.append(chunk)

                return current, _decode_html(b"".join(chunks), content_type)
        except BlockedURL:
            raise
        except FetchFailedError:
            raise
        except httpx.TimeoutException as exc:
            raise FetchFailedError("Waktu tunggu koneksi ke website habis.") from exc
        except httpx.HTTPError as exc:
            raise FetchFailedError(f"Gagal mengakses website: {exc}") from exc

    raise FetchFailedError("Terlalu banyak redirect pada website.")


def _check_robots_allowed(
    client: httpx.Client,
    base_url: str,
    target_url: str,
    *,
    resolve: Resolver,
    timeout: float,
) -> bool:
    parts = urlsplit(base_url)
    robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"
    try:
        _, text = _fetch_one(client, robots_url, resolve=resolve, require_html=False, timeout=timeout)
    except BlockedURL:
        raise
    except FetchFailedError:
        return True
    parser = RobotFileParser()
    parser.parse(text.splitlines())
    return parser.can_fetch(USER_AGENT, target_url)


def _discover_contact_urls(base_url: str, html: str) -> list[str]:
    base_parts = urlsplit(base_url)
    base_host = (base_parts.hostname or "").lower()
    candidates: dict[str, None] = {}

    for match in _HREF_RE.finditer(html):
        href = match.group(1).strip()
        if href.lower().startswith(("mailto:", "tel:", "javascript:")):
            continue
        full = urljoin(base_url, href)
        parts = urlsplit(full)
        if parts.scheme not in {"http", "https"}:
            continue
        if (parts.hostname or "").lower() != base_host:
            continue
        path_lower = parts.path.lower()
        if any(token in path_lower for token in ("kontak", "contact", "about", "hubungi")):
            clean_url = f"{parts.scheme}://{parts.netloc}{parts.path}"
            if clean_url.rstrip("/") != base_url.rstrip("/"):
                candidates[clean_url] = None

    for path in _CONTACT_PATHS:
        fallback = f"{base_parts.scheme}://{base_parts.netloc}{path}"
        if fallback.rstrip("/") != base_url.rstrip("/"):
            candidates[fallback] = None

    return list(candidates)[: MAX_PAGES_PER_SITE - 1]


def _extract_emails_from_html(html: str) -> list[str]:
    cleaned = _SCRIPT_STYLE_RE.sub(" ", html)
    return extract_role_emails(cleaned)


def crawl_website(
    url: str,
    *,
    resolve: Resolver = system_resolver,
    client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> CrawlResult:
    """Crawl homepage + up to 2 contact/about pages safely and extract role emails."""
    check_url(url, resolve=resolve)
    owns_client = client is None
    http = client or httpx.Client(verify=True, follow_redirects=False, timeout=timeout)
    try:
        if not _check_robots_allowed(http, url, url, resolve=resolve, timeout=timeout):
            return CrawlResult(emails=[], pages_fetched=0, blocked_by_robots=True)

        final_home, home_html = _fetch_one(http, url, resolve=resolve, require_html=True, timeout=timeout)
        pages_fetched = 1
        found: dict[str, None] = dict.fromkeys(_extract_emails_from_html(home_html))

        if not found:
            for contact_url in _discover_contact_urls(final_home, home_html):
                if pages_fetched >= MAX_PAGES_PER_SITE:
                    break
                sleep_fn(PER_HOST_DELAY_SECONDS)
                try:
                    _, sub_html = _fetch_one(
                        http, contact_url, resolve=resolve, require_html=True, timeout=timeout
                    )
                except BlockedURL:
                    raise
                except FetchFailedError:
                    continue
                pages_fetched += 1
                for email in _extract_emails_from_html(sub_html):
                    found[email] = None
                if found:
                    break

        return CrawlResult(emails=list(found), pages_fetched=pages_fetched)
    finally:
        if owns_client:
            http.close()
