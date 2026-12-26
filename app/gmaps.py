"""Optional Google Maps single-page Playwright scraper (D3). All selectors live here."""

from __future__ import annotations

import hashlib
import random
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote_plus

from app.contacts import normalize_phone_id
from app.db import LeadInput
from app.leads import normalize_website

# All fragile Google Maps DOM selectors are isolated in one dict (D3).
GMAPS_SELECTORS: dict[str, str] = {
    "result_card": 'div[role="feed"] > div:has(a[href*="/maps/place/"])',
    "place_link": 'a[href*="/maps/place/"]',
    "title": ".fontHeadlineSmall",
    "website": 'a[data-value="Website"]',
    "phone_button": 'button[data-item-id^="phone:"]',
    "address_button": 'button[data-item-id="address"]',
}

DEFAULT_MIN_DELAY = 3.0
DEFAULT_MAX_DELAY = 8.0


class ScrapeEmptyError(RuntimeError):
    """Raised when scraping yields zero valid business cards."""


def parse_gmaps_cards(cards: Iterable[dict[str, Any]]) -> list[LeadInput]:
    """Convert raw scraped card dicts into LeadInputs; skips broken cards without crashing."""
    now = datetime.now(UTC)
    results: dict[str, LeadInput] = {}

    for card in cards:
        if not isinstance(card, dict):
            continue
        try:
            name = " ".join(str(card.get("name") or "").split())
            if not name:
                continue
            address = " ".join(str(card.get("address") or "").split()) or None
            raw_href = str(card.get("href") or "").strip()
            identity = raw_href or f"{name.casefold()}|{(address or '').casefold()}"
            source_ref = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
            raw_phone = str(card.get("phone") or "").strip()
            raw_website = str(card.get("website") or "").strip() or None
            results[source_ref] = LeadInput(
                source="gmaps",
                source_ref=source_ref,
                name=name,
                category=" ".join(str(card.get("category") or "").split()) or None,
                address=address,
                website=normalize_website(raw_website),
                phone=normalize_phone_id(raw_phone) if raw_phone else None,
                fetched_at=now,
            )
        except Exception:  # noqa: BLE001
            # Resilient against a single broken card (Phase 5 acceptance)
            continue

    return list(results.values())


def scrape_gmaps_page(
    query: str,
    *,
    min_delay: float = DEFAULT_MIN_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
    sleep_fn: Callable[[float], None] = time.sleep,
    rand_fn: Callable[[float, float], float] = random.uniform,
    card_extractor: Callable[[str], Iterable[dict[str, Any]]] | None = None,
) -> list[LeadInput]:
    """Scrape a single Google Maps search page with a 3-8s human-like delay (D3)."""
    clean_query = " ".join(query.split())
    if not clean_query:
        raise ValueError("Kata kunci pencarian Google Maps wajib diisi.")

    delay = rand_fn(min_delay, max_delay)
    if delay > 0:
        sleep_fn(delay)

    if card_extractor is not None:
        raw_cards = card_extractor(clean_query)
    else:
        raw_cards = _playwright_extract_cards(clean_query)

    leads = parse_gmaps_cards(raw_cards)
    if not leads:
        raise ScrapeEmptyError("Tidak ada kartu usaha valid yang berhasil diambil dari Google Maps.")
    return leads


def _playwright_extract_cards(query: str) -> list[dict[str, Any]]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ScrapeEmptyError(
            "Playwright belum terpasang. Jalankan 'pip install playwright && playwright install chromium'."
        ) from exc

    url = f"https://www.google.com/maps/search/{quote_plus(query)}"
    extracted: list[dict[str, Any]] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(locale="id-ID")
            page.goto(url, wait_until="domcontentloaded", timeout=20_000)
            page.wait_for_timeout(3_000)
            cards = page.locator(GMAPS_SELECTORS["result_card"])
            count = min(cards.count(), 20)
            for idx in range(count):
                card = cards.nth(idx)
                try:
                    link = card.locator(GMAPS_SELECTORS["place_link"]).first
                    href = link.get_attribute("href") or ""
                    name = (
                        card.locator(GMAPS_SELECTORS["title"]).first.inner_text(timeout=1_000)
                        if card.locator(GMAPS_SELECTORS["title"]).count()
                        else (link.get_attribute("aria-label") or "")
                    )
                    website = (
                        card.locator(GMAPS_SELECTORS["website"]).first.get_attribute("href")
                        if card.locator(GMAPS_SELECTORS["website"]).count()
                        else None
                    )
                    extracted.append({"name": name, "href": href, "website": website})
                except Exception:  # noqa: BLE001
                    continue
        finally:
            browser.close()
    return extracted
