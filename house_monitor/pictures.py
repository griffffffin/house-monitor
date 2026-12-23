"""How many pictures an ad has, for holding back the new ones with hardly any.

The result lists mostly show only the first picture or three, so the count is
read from the ad's own page. Only the sources below can be counted; a copy of
the same ad on any other source goes by the count found here (monitor.py).
None always means "unknown", never "no pictures": an ad is only held back on
a count that was actually read.
"""

import json
import logging
import re
from typing import Callable, Dict, Optional

import aiohttp

from .fetch import fetch_page
from .models import Listing


def _count_willhaben(html_text: str) -> Optional[int]:
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html_text, re.S)
    if not match:
        return None
    advert = json.loads(match.group(1))["props"]["pageProps"]["advertDetails"]
    return len(advert["advertImageList"]["advertImage"])


def _count_is24_family(html_text: str) -> Optional[int]:
    """ImmoScout24, Immodirekt and Immobilien.net serve the same uploads: each
    picture has its own id, repeated on the page for every size. Older uploads
    have no number in the middle."""
    ids = set(re.findall(r"012\.[0-9A-Za-z]+-(?:\d+-)?[0-9a-f]{32}", html_text))
    return len(ids) or None


def _count_wohnnet(html_text: str) -> Optional[int]:
    match = re.search(r"\bBild 1 von (\d+)", html_text)
    return int(match.group(1)) if match else None


# Listing.source -> the counter of its ad page. AlleImmobilien isn't here: its
# search API lists every picture, so its listings arrive with the count set.
PICTURE_COUNTERS: Dict[str, Callable[[str], Optional[int]]] = {
    "willhaben.at": _count_willhaben,
    "ImmoScout24": _count_is24_family,
    "immodirekt.at": _count_is24_family,
    "immobilien.net": _count_is24_family,
    "wohnnet.at": _count_wohnnet,
}


async def picture_count(
    session: Optional[aiohttp.ClientSession], listing: Listing
) -> Optional[int]:
    """The ad's number of pictures, or None if it can't be told (a source we
    can't count, a failed request, a changed page)."""
    if listing.pictures is not None:
        return listing.pictures
    counter = PICTURE_COUNTERS.get(listing.source)
    if counter is None or session is None:
        return None
    try:
        return counter(await fetch_page(session, listing.url))
    except Exception as e:
        logging.warning(f"Picture count failed: {listing.url}: {type(e).__name__}: {e}")
        return None
