import json
import logging
from datetime import datetime
from typing import List, Optional, Tuple

import aiohttp

from ..config import (
    ALLEIMMOBILIEN_API_URL,
    ALLEIMMOBILIEN_BASE_URL,
    ALLEIMMOBILIEN_PAGE_SIZE,
    ALLEIMMOBILIEN_PROBE_SEARCH,
    ALLEIMMOBILIEN_SEARCH,
    EUR_PRICE_FROM,
    EUR_PRICE_TO,
)
from ..fetch import HTTPStatusError, post_text
from ..models import Listing


class AlleImmobilienScraper:
    """
    alleimmobilien.at – the brokers' portal ("Das Immobilienportal der
    Makler"), houses and special objects (Sonderobjekt) for sale in Austria,
    read from the search API its Next.js /housing page calls.
    Search: POST https://api.alleimmobilien.at/search/propileya with
            ALLEIMMOBILIEN_SEARCH + {"currentPageIndex", "itemsPerPage"} —
            the price range is applied by the server (both ends inclusive),
            pages are 0-indexed, at most 100 items per page, `numFound` is
            the site's total; a page past the end comes back empty.
    Item:   id (negative for most imported ads, positive for some), title,
            slug, prices.sellPriceNumeric (null = "Preis auf Anfrage"),
            postcode, place and address (the street, when the broker gave
            one) — they feed the SITE_BLACKLIST check.
    ID:     alle_<id>; URL: https://alleimmobilien.at/housing/<slug>__<id>
    """

    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        # True when the last fetch_listings() ended on an error, i.e. the
        # returned list may be missing pages — the monitor's same-day retry
        # loop re-runs the sources that set this flag.
        self.incomplete = False
        # (items received, the site's own total) from the last complete
        # fetch — the daily error check compares the two (health.py).
        self.coverage: Optional[Tuple[int, int]] = None

    async def _search(self, search: dict, page: int, page_size: int) -> dict:
        body = {**search, "currentPageIndex": page, "itemsPerPage": page_size}
        # A search, safe to repeat: post_text retries a dropped connection.
        status, text = await post_text(self.session, ALLEIMMOBILIEN_API_URL, json=body)
        if status != 200:
            raise HTTPStatusError(status)
        data = json.loads(text) if text.strip() else {}
        return data if isinstance(data, dict) else {}

    def _parse_items(self, data: dict) -> list:
        results = []
        for item in data.get("objects") or []:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            raw_id = item["id"]
            title = str(item.get("title") or "").strip() or f"AlleImmobilien #{raw_id}"
            try:
                price = float((item.get("prices") or {}).get("sellPriceNumeric") or 0)
            except (TypeError, ValueError):
                price = 0.0
            slug = str(item.get("slug") or "").strip()
            url = f"{ALLEIMMOBILIEN_BASE_URL}/housing/{slug}__{raw_id}"
            town = " ".join(
                str(item.get(key) or "").strip() for key in ("postcode", "place")
            ).strip()
            location = ", ".join(
                part for part in (town, str(item.get("address") or "").strip()) if part
            )
            images = item.get("imageList")
            pictures = len(images) if isinstance(images, list) else None
            results.append((f"alle_{raw_id}", title, url, price, location, pictures))
        return results

    async def fetch_listings(self) -> List[Listing]:
        self.incomplete = False
        self.coverage = None
        received = reported = 0
        results: List[Listing] = []
        seen_ids: set = set()
        page = 0
        while True:
            logging.info(f"AlleImmobilien: API page {page}")
            try:
                data = await self._search(ALLEIMMOBILIEN_SEARCH, page, ALLEIMMOBILIEN_PAGE_SIZE)
            except HTTPStatusError as e:
                logging.warning(f"AlleImmobilien: {e} on API page {page}")
                break
            except Exception as e:
                logging.error(f"AlleImmobilien: error on API page {page}: {type(e).__name__}: {e}")
                self.incomplete = True
                break

            page_cards = self._parse_items(data)
            logging.info(f"AlleImmobilien: {len(page_cards)} items on API page {page}")
            if page == 0:
                reported = int(data.get("numFound") or 0)
            page_size = len(data.get("objects") or [])
            received += page_size
            new_on_page = 0
            for listing_id, title, url, price, location, pictures in page_cards:
                if listing_id in seen_ids:
                    continue
                seen_ids.add(listing_id)
                new_on_page += 1
                if price == 0.0:
                    logging.info(f"AlleImmobilien: skipped (price=0): {title}")
                    continue
                # The API already filtered the range; this is a safety net.
                if not (EUR_PRICE_FROM <= price <= EUR_PRICE_TO):
                    continue
                now = datetime.now().isoformat()
                results.append(
                    Listing(
                        id=listing_id,
                        title=title,
                        price=price,
                        url=url,
                        source="alleimmobilien.at",
                        first_seen=now,
                        last_seen=now,
                        location=location,
                        pictures=pictures,
                    )
                )
            # Stop on a short page, at the site's own total, or on a page that
            # brought nothing new (a server ignoring the page index would
            # otherwise send the same page forever).
            if (
                page_size < ALLEIMMOBILIEN_PAGE_SIZE
                or (reported and received >= reported)
                or not new_on_page
            ):
                break
            page += 1

        if not self.incomplete:
            self.coverage = (received, reported)
        logging.info(f"AlleImmobilien: {len(results)} listings")
        return results

    async def probe(self) -> list:
        """Page 1 of the same API search without the price range, parsed like
        a normal page — for the daily source health check (house_monitor/health.py)."""
        return self._parse_items(await self._search(ALLEIMMOBILIEN_PROBE_SEARCH, 0, 20))
