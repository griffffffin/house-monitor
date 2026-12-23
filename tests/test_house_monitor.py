"""Regression tests for the house_monitor package.

Run from the project root:
    python3 -m pytest tests/ -v

Dependencies (what house_monitor itself needs, plus pytest and the dev tools):
    pip install -r requirements-dev.txt

These tests make no real network calls and send no real email — they only
exercise the parsing/filtering/serialization logic in the package, against
hand-built HTML/data fixtures.
"""

import asyncio
import contextlib
import errno
import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import time
import types
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp
import pytest
from bs4 import BeautifulSoup

from house_monitor import health as _health
from house_monitor import main as _main
from house_monitor import monitor as _hm_module
from house_monitor import scrapers as _scrapers_module
from house_monitor import startup as _startup
from house_monitor.fetch import HTTPStatusError, fetch_bytes, fetch_text, post_text
from house_monitor.pictures import PICTURE_COUNTERS


@pytest.fixture(scope="session")
def hm():
    return _hm_module


# Where the monitors _new_monitor() makes keep their state: a directory that
# doesn't exist, so a test that saves without choosing a path writes nothing
# (the state_file fixture points them into the test's tmp_path instead).
_MONITOR_STATE = {
    "data_file": os.path.join(os.sep, "nonexistent-house-monitor-state", "seen-houses.json"),
    "health_state_file": os.path.join(
        os.sep, "nonexistent-house-monitor-state", "health-check-state.json"
    ),
}


def _new_monitor(hm):
    """A HouseMonitor instance without __init__'s side effects (opening the log file)."""
    monitor = hm.HouseMonitor.__new__(hm.HouseMonitor)
    monitor.data_file = _MONITOR_STATE["data_file"]
    monitor.health_state_file = _MONITOR_STATE["health_state_file"]
    monitor.seen = {}
    monitor.session = None
    monitor.day_counts = {}
    monitor.today_errors = {}
    monitor.last_email_ok = True
    monitor.day_late = []
    monitor.held_back = {}
    monitor.recheck_known = False
    return monitor


# ---------------------------------------------------------------------------
# Encoding fix (the Goldgrube mojibake bug)
# ---------------------------------------------------------------------------


class TestDecodeUtf8OrLatin1:
    def test_utf8_bytes_declared_as_latin1_decode_correctly(self, hm):
        # Exact reproduction of the bug: the server sends UTF-8, but the
        # Content-Type header incorrectly declares iso-8859-1 -> this used
        # to produce mojibake.
        raw = "Zentral und doch im Grünen".encode("utf-8")
        assert hm.decode_utf8_or_latin1(raw, "iso-8859-1") == "Zentral und doch im Grünen"

    def test_utf8_bytes_with_no_declared_charset(self, hm):
        raw = "Köflach".encode("utf-8")
        assert hm.decode_utf8_or_latin1(raw, None) == "Köflach"

    def test_genuine_latin1_bytes_fall_back_correctly(self, hm):
        # If the bytes really are latin-1 (not valid UTF-8), the fallback must kick in.
        raw = "Köflach".encode("latin-1")
        assert hm.decode_utf8_or_latin1(raw, "iso-8859-1") == "Köflach"

    def test_undecodable_bytes_do_not_raise(self, hm):
        raw = b"\xff\xfe\x00broken"
        result = hm.decode_utf8_or_latin1(raw, "utf-8")
        assert isinstance(result, str)


# ---------------------------------------------------------------------------
# Shared German price-parsing helper (parse_de_price) — used by more than 10
# of the 17 scrapers; previously each had its own near-identical, repeated
# regex+replace logic.
# ---------------------------------------------------------------------------


class TestParseDePrice:
    def test_thousands_and_decimal_separators(self, hm):
        assert hm.parse_de_price("139.000,00") == 139000.0

    def test_thousands_without_decimal(self, hm):
        assert hm.parse_de_price("45.000 €") == 45000.0

    def test_currency_symbol_and_nbsp(self, hm):
        assert hm.parse_de_price("€\xa059.999,00") == 59999.0

    def test_extracts_number_from_surrounding_text(self, hm):
        assert hm.parse_de_price("Kaufpreis: 18.000,00 €") == 18000.0

    def test_small_number_no_separator(self, hm):
        assert hm.parse_de_price("3.290") == 3290.0

    def test_empty_string_returns_zero(self, hm):
        assert hm.parse_de_price("") == 0.0

    def test_no_digits_returns_zero(self, hm):
        assert hm.parse_de_price("Preis auf Anfrage") == 0.0

    def test_placeholder_dash_returns_zero(self, hm):
        assert hm.parse_de_price("-") == 0.0


# ---------------------------------------------------------------------------
# Goldgrube price parsing
# ---------------------------------------------------------------------------


class TestGoldgrubePriceParsing:
    @staticmethod
    def _span(text):
        return BeautifulSoup(f"<span>{text}</span>", "html.parser").span

    def test_thousands_and_decimal_separators(self, hm):
        assert hm.GoldgrubeScraper._parse_price(self._span("139.000,00")) == 139000.0

    def test_price_with_currency_symbol_and_nbsp(self, hm):
        assert hm.GoldgrubeScraper._parse_price(self._span("€\xa059.999,00")) == 59999.0

    def test_empty_span_returns_zero(self, hm):
        assert hm.GoldgrubeScraper._parse_price(self._span("")) == 0.0

    def test_none_span_returns_zero(self, hm):
        assert hm.GoldgrubeScraper._parse_price(None) == 0.0

    def test_no_digits_returns_zero(self, hm):
        assert hm.GoldgrubeScraper._parse_price(self._span("Preis auf Anfrage")) == 0.0


# ---------------------------------------------------------------------------
# Cross-platform duplicate detection
# ---------------------------------------------------------------------------


class TestTitleSimilarity:
    def test_identical_titles_match(self, hm):
        monitor = _new_monitor(hm)
        assert monitor._titles_similar("Haus in Graz", "Haus in Graz")

    def test_case_and_whitespace_insensitive(self, hm):
        monitor = _new_monitor(hm)
        assert monitor._titles_similar("  Haus IN Graz  ", "haus in graz")

    def test_substring_match_counts_as_similar(self, hm):
        # Real case: one portal appends "Provisionsfrei" to the same title.
        monitor = _new_monitor(hm)
        assert monitor._titles_similar(
            "Mobilheim nähe Sieghartskirchen",
            "Mobilheim nähe Sieghartskirchen Provisionsfrei",
        )

    def test_short_generic_title_is_not_a_substring_match(self, hm):
        # Regression (2026-09-24): an unrelated April listing titled just
        # "Mobilheim" at the same price swallowed a real price drop
        # on all three portals, because "mobilheim" is a substring of it.
        monitor = _new_monitor(hm)
        assert not monitor._titles_similar(
            "Mobilheim", "GEMÜTLICHES MOBILHEIM - IDEAL FÜR ZWEI PERSONEN"
        )
        assert not monitor._titles_similar("Haus", "Bauernhaus in Sonnenlage mit Grundstück")

    def test_short_titles_still_match_exactly(self, hm):
        monitor = _new_monitor(hm)
        assert monitor._titles_similar("Mobilheim", "mobilheim")

    def test_emphasis_punctuation_is_ignored(self, hm):
        monitor = _new_monitor(hm)
        assert monitor._titles_similar("Kein Hauptwohnsitz", "Kein Hauptwohnsitz!")
        assert monitor._titles_similar("Wohn- oder Freizeitdomizil", "WOHN- ODER FREIZEITDOMIZIL?")

    def test_plus_and_star_decoration_is_ignored(self, hm):
        # Immokralle and Findheim strip the decoration other portals keep.
        monitor = _new_monitor(hm)
        assert monitor._titles_similar(
            "+ TOP + Ferienhaus am See mit Garten", "TOP Ferienhaus am See mit Garten"
        )
        assert monitor._titles_similar(
            "*** Neu renoviert *** Haus mit Garten", "Neu renoviert  Haus mit Garten"
        )

    def test_euro_sign_matches_eur(self, hm):
        # Willhaben writes "EUR" where the other portals keep "€".
        monitor = _new_monitor(hm)
        assert monitor._titles_similar(
            "Ferienhaus am See um nur EUR 24.500,-", "Ferienhaus am See um nur € 24.500,-"
        )
        assert monitor._titles_similar(
            "Haus mit Garten um 24.500 EUR", "Haus mit Garten um 24.500€"
        )

    def test_decorated_eur_title_matches_truncated_immokralle_copy(self, hm):
        # Regression (2026-10-10): a price drop went out twice — Willhaben's
        # "+ … + … um nur EUR 24.500,-" and Immokralle's bare copy, cut off
        # after "€ 24", didn't match.
        monitor = _new_monitor(hm)
        assert monitor._titles_similar(
            "+ TOP + Ferienhaus am See - ruhige Lage um nur EUR 24.500,-",
            "TOP Ferienhaus am See - ruhige Lage um nur € 24",
        )

    def test_substring_must_end_on_a_word_boundary(self, hm):
        monitor = _new_monitor(hm)
        assert not monitor._titles_similar("Tiefgaragenplatz Nr. 4", "Tiefgaragenplatz Nr. 42")

    def test_html_entities_are_unescaped_before_compare(self, hm):
        monitor = _new_monitor(hm)
        assert monitor._titles_similar("Haus &amp; Garten", "Haus & Garten")

    def test_apostrophe_variants_are_normalized(self, hm):
        monitor = _new_monitor(hm)
        assert monitor._titles_similar("Bauer's Haus", "Bauer’s Haus")

    def test_double_quote_variants_are_normalized(self, hm):
        # Same listing re-syndicated with vs without quotes around a word must
        # still count as similar (real case: Immodirekt vs Immokralle/IS24).
        monitor = _new_monitor(hm)
        assert monitor._titles_similar(
            'Premium Tiny House "Igluhut" - sofort verfügbar',
            "Premium Tiny House Igluhut - sofort verfügbar",
        )

    def test_unrelated_titles_do_not_match(self, hm):
        monitor = _new_monitor(hm)
        assert not monitor._titles_similar("Haus in Graz", "Wohnung in Wien")


class TestAlreadySeenElsewhere:
    @staticmethod
    def _listing(hm, id_, title, price, source="test", url="http://x", days_ago=0):
        # Timestamps are relative to "now": DB entries older than
        # DUPLICATE_LOOKBACK_DAYS are deliberately ignored by the dedup check.
        ts = (datetime.now() - timedelta(days=days_ago)).isoformat()
        return hm.Listing(
            id=id_,
            title=title,
            price=price,
            url=url,
            source=source,
            first_seen=ts,
            last_seen=ts,
        )

    def test_stale_db_entry_is_not_a_live_duplicate(self, hm):
        # An identical title at the same price, but last seen months ago,
        # can't be a copy of a listing that shows up today.
        monitor = _new_monitor(hm)
        stale = self._listing(
            hm, "a_1", "Haus in Graz", 50000.0, days_ago=hm.DUPLICATE_LOOKBACK_DAYS + 30
        )
        monitor.seen = {"a_1": stale}
        candidate = self._listing(hm, "b_1", "Haus in Graz", 50000.0)
        assert not monitor._already_seen_elsewhere(candidate)

    def test_recently_seen_db_entry_is_still_a_duplicate(self, hm):
        monitor = _new_monitor(hm)
        recent = self._listing(hm, "a_1", "Haus in Graz", 50000.0, days_ago=3)
        monitor.seen = {"a_1": recent}
        candidate = self._listing(hm, "b_1", "Haus in Graz", 50000.0)
        assert monitor._already_seen_elsewhere(candidate)

    def test_unparseable_last_seen_is_kept(self, hm):
        monitor = _new_monitor(hm)
        existing = self._listing(hm, "a_1", "Haus in Graz", 50000.0)
        existing.last_seen = "not-a-timestamp"
        monitor.seen = {"a_1": existing}
        candidate = self._listing(hm, "b_1", "Haus in Graz", 50000.0)
        assert monitor._already_seen_elsewhere(candidate)

    def test_matches_against_persistent_db(self, hm):
        monitor = _new_monitor(hm)
        existing = self._listing(hm, "a_1", "Haus in Graz", 50000.0)
        monitor.seen = {"a_1": existing}
        candidate = self._listing(hm, "b_1", "Haus in Graz", 50000.0)
        assert monitor._already_seen_elsewhere(candidate)

    def test_generic_short_title_at_same_price_does_not_hide_listing(self, hm):
        # The 2026-09-24 case end-to-end: a stale, unrelated
        # "Mobilheim" entry at the same price must not count as a duplicate.
        monitor = _new_monitor(hm)
        monitor.seen = {"wh_1": self._listing(hm, "wh_1", "Mobilheim", 18000.0)}
        candidate = self._listing(
            hm, "heger_1", "GEMÜTLICHES MOBILHEIM - IDEAL FÜR ZWEI PERSONEN", 18000.0
        )
        assert not monitor._already_seen_elsewhere(candidate)

    def test_different_price_does_not_match(self, hm):
        monitor = _new_monitor(hm)
        existing = self._listing(hm, "a_1", "Haus in Graz", 50000.0)
        monitor.seen = {"a_1": existing}
        candidate = self._listing(hm, "b_1", "Haus in Graz", 51000.0)
        assert not monitor._already_seen_elsewhere(candidate)

    def test_matches_against_same_run_batch(self, hm):
        monitor = _new_monitor(hm)
        other = self._listing(hm, "b_1", "Haus in Graz", 50000.0)
        candidate = self._listing(hm, "c_1", "Haus in Graz", 50000.0)
        assert monitor._already_seen_elsewhere(candidate, also_check=[other])

    def test_cross_platform_quote_variant_is_deduped(self, hm):
        # Regression: the Koblach "Igluhut" tiny house came in from both
        # Immodirekt and Immokralle (an IS24 expose) with the only title
        # difference being the quotes around "Igluhut"; at the same price it
        # must be recognized as a duplicate.
        monitor = _new_monitor(hm)
        existing = self._listing(
            hm,
            "imd_1",
            'Premium Tiny House "Igluhut" - sofort verfügbar',
            39900.0,
            source="immodirekt.at",
        )
        monitor.seen = {"imd_1": existing}
        candidate = self._listing(
            hm,
            "ik_1",
            "Premium Tiny House Igluhut - sofort verfügbar",
            39900.0,
            source="immokralle.com",
        )
        assert monitor._already_seen_elsewhere(candidate)

    def test_shared_url_object_id_dedupes_across_platforms(self, hm):
        # Robust layer: Immodirekt and Immokralle (an IS24 expose) carry the
        # SAME 24-hex object id in the URL. Even with divergent titles AND a
        # different price, it must be recognized as the same object.
        monitor = _new_monitor(hm)
        existing = self._listing(
            hm,
            "imd_1",
            "Premium Tiny House Igluhut - sofort verfügbar",
            39900.0,
            source="immodirekt.at",
            url=(
                "https://www.immodirekt.at/immobilie/6842-koblach/"
                "premium-tiny-house-igluhut-sofort-verfuegbar-"
                "6a9848d484bfba0be7803920/"
            ),
        )
        monitor.seen = {"imd_1": existing}
        candidate = self._listing(
            hm,
            "ik_1",
            "Ganz anderer Titel des Portals",  # title diverges
            41000.0,  # price diverges too
            source="immokralle.com",
            url=(
                "https://www.immobilienscout24.at/expose/"
                "6a9848d484bfba0be7803920?utm_source=alleskralle.com"
            ),
        )
        assert monitor._already_seen_elsewhere(candidate)

    def test_object_key_none_does_not_false_match(self, hm):
        # Two listings without a 24-hex id in the URL must not be deduped by
        # the object-id layer just because both keys are None.
        monitor = _new_monitor(hm)
        existing = self._listing(hm, "wh_1", "Haus A", 30000.0, url="https://willhaben.at/x-111/")
        monitor.seen = {"wh_1": existing}
        candidate = self._listing(
            hm, "dd_1", "Haus B", 30000.0, url="https://dingdong.at/immobilien/y-222"
        )
        assert not monitor._already_seen_elsewhere(candidate)

    def test_goldgrube_mojibake_title_would_not_have_matched(self, hm):
        # This test documents WHY the encoding fix matters: with a mojibake
        # title, duplicate detection fails to recognize it's the same listing.
        monitor = _new_monitor(hm)
        existing = self._listing(
            hm, "a_1", "Zentral und doch im GrÃ¼nen", 60000.0, source="goldgrube.at"
        )
        monitor.seen = {"a_1": existing}
        candidate = self._listing(
            hm, "b_1", "Zentral und doch im Grünen", 60000.0, source="willhaben.at"
        )
        assert not monitor._already_seen_elsewhere(candidate)


# ---------------------------------------------------------------------------
# Email body formatting
# ---------------------------------------------------------------------------


class TestBuildEmailBody:
    @staticmethod
    def _listing(hm, **kwargs):
        defaults = dict(
            id="x",
            title="Haus",
            price=10000.0,
            url="http://x",
            source="test",
            first_seen="now",
            last_seen="now",
        )
        defaults.update(kwargs)
        return hm.Listing(**defaults)

    def test_new_listings_sorted_by_price_ascending(self, hm):
        monitor = _new_monitor(hm)
        cheap = self._listing(hm, id="a", title="Cheap house", price=10000.0)
        expensive = self._listing(hm, id="b", title="Expensive house", price=60000.0)
        body = monitor._build_email_body([expensive, cheap])
        assert body.index("Cheap house") < body.index("Expensive house")

    def test_new_listings_appear_before_price_changes(self, hm):
        monitor = _new_monitor(hm)
        changed = self._listing(
            hm, id="a", title="Changed", price=20000.0, price_changed=True, old_price=25000.0
        )
        new = self._listing(hm, id="b", title="New listing", price=90000.0)
        body = monitor._build_email_body([changed, new])
        assert body.index("New listing") < body.index("Changed")

    def test_price_change_shows_old_and_new_price(self, hm):
        monitor = _new_monitor(hm)
        changed = self._listing(
            hm, id="a", title="Changed", price=20000.0, price_changed=True, old_price=25000.0
        )
        body = monitor._build_email_body([changed])
        assert "25 000" in body and "20 000" in body

    def test_price_uses_space_as_thousands_separator(self, hm):
        monitor = _new_monitor(hm)
        listing = self._listing(hm, id="a", title="House", price=1234000.0)
        body = monitor._build_email_body([listing])
        assert "1 234 000" in body
        assert "1234000" not in body

    def test_no_emoji_in_body(self, hm):
        monitor = _new_monitor(hm)
        new_listing = self._listing(hm, id="a", title="New house", price=10000.0)
        changed = self._listing(
            hm, id="b", title="Changed house", price=20000.0, price_changed=True, old_price=25000.0
        )
        body = monitor._build_email_body([new_listing, changed])
        assert "🆕" not in body and "📉" not in body

    def test_listing_shows_console_display_name_inline(self, hm):
        monitor = _new_monitor(hm)
        listing = self._listing(hm, id="a", title="House", price=10000.0, source="sonnberger.at")
        body = monitor._build_email_body([listing])
        assert "House (Sonnberger)" in body
        assert "sonnberger.at" not in body


# ---------------------------------------------------------------------------
# JSON DB round-trip (Listing <-> dict serialization)
# ---------------------------------------------------------------------------


class TestDbRoundTrip:
    def test_save_and_load_preserve_listing_data(self, hm, tmp_path):
        listing = hm.Listing(
            id="is24_1",
            title="Test house",
            price=45000.0,
            url="http://example.com",
            source="ImmoScout24",
            first_seen="2026-01-01T00:00:00",
            last_seen="2026-01-01T00:00:00",
        )
        monitor = _new_monitor(hm)
        monitor.seen = {listing.id: listing}

        data_file = tmp_path / "roundtrip.json"
        monitor.data_file = str(data_file)
        asyncio.run(monitor._save_db())
        reloaded = _new_monitor(hm)
        reloaded.data_file = monitor.data_file
        asyncio.run(reloaded._load_db())

        assert reloaded.seen["is24_1"].title == "Test house"
        assert reloaded.seen["is24_1"].price == 45000.0

    def test_price_changed_and_old_price_not_persisted(self, hm, tmp_path):
        listing = hm.Listing(
            id="is24_1",
            title="Test house",
            price=45000.0,
            url="http://example.com",
            source="ImmoScout24",
            first_seen="2026-01-01T00:00:00",
            last_seen="2026-01-01T00:00:00",
            price_changed=True,
            old_price=50000.0,
        )
        monitor = _new_monitor(hm)
        monitor.seen = {listing.id: listing}

        data_file = tmp_path / "no_transient_fields.json"
        monitor.data_file = str(data_file)
        asyncio.run(monitor._save_db())
        saved = json.loads(data_file.read_text(encoding="utf-8"))

        assert "price_changed" not in saved["is24_1"]
        assert "old_price" not in saved["is24_1"]


class TestLoadDbResilience:
    """Regression test for _load_db: a single corrupt entry must never wipe
    out the whole DB — otherwise every already-seen listing would look "new"
    on the next run, sending a flood of duplicate emails."""

    def test_skips_corrupt_entry_keeps_valid_ones(self, hm, tmp_path):
        data_file = tmp_path / "partially_corrupt.json"
        data_file.write_text(
            json.dumps(
                {
                    "good_1": {
                        "id": "good_1",
                        "title": "Good house 1",
                        "price": 10000.0,
                        "url": "http://x",
                        "source": "s",
                        "first_seen": "t",
                        "last_seen": "t",
                    },
                    "corrupt_1": {
                        "id": "corrupt_1",
                        "title": "Corrupt",
                        "price": 20000.0,
                        "url": "http://x",
                        "source": "s",
                        "first_seen": "t",
                        "last_seen": "t",
                        "unexpected_field": "this does not exist on Listing",
                    },
                    "good_2": {
                        "id": "good_2",
                        "title": "Good house 2",
                        "price": 30000.0,
                        "url": "http://x",
                        "source": "s",
                        "first_seen": "t",
                        "last_seen": "t",
                    },
                }
            ),
            encoding="utf-8",
        )

        monitor = _new_monitor(hm)
        monitor.data_file = str(data_file)
        asyncio.run(monitor._load_db())

        assert set(monitor.seen.keys()) == {"good_1", "good_2"}
        assert monitor.seen["good_1"].price == 10000.0
        assert monitor.seen["good_2"].price == 30000.0

    def test_missing_required_field_is_skipped_not_fatal(self, hm, tmp_path):
        data_file = tmp_path / "missing_field.json"
        data_file.write_text(
            json.dumps(
                {
                    "good_1": {
                        "id": "good_1",
                        "title": "Good house",
                        "price": 10000.0,
                        "url": "http://x",
                        "source": "s",
                        "first_seen": "t",
                        "last_seen": "t",
                    },
                    "corrupt_1": {
                        "id": "corrupt_1",
                        "title": "Incomplete",
                        # 'url', 'source', 'first_seen', 'last_seen' are missing
                    },
                }
            ),
            encoding="utf-8",
        )

        monitor = _new_monitor(hm)
        monitor.data_file = str(data_file)
        asyncio.run(monitor._load_db())

        assert set(monitor.seen.keys()) == {"good_1"}


class TestSaveDbAtomic:
    """Regression test for _save_db: the save writes to a temp file first,
    then an atomic os.replace() moves it to the final name, so an
    interrupted/failed write can never corrupt or empty the existing
    database file."""

    @staticmethod
    def _monitor_with_one_listing(hm):
        monitor = _new_monitor(hm)
        monitor.seen = {
            "x": hm.Listing(
                id="x",
                title="T",
                price=1.0,
                url="http://x",
                source="s",
                first_seen="t",
                last_seen="t",
            )
        }
        return monitor

    def test_no_leftover_tmp_file_after_successful_save(self, hm, tmp_path):
        data_file = tmp_path / "atomic.json"
        monitor = self._monitor_with_one_listing(hm)

        monitor.data_file = str(data_file)
        asyncio.run(monitor._save_db())

        assert data_file.exists()
        assert not Path(f"{data_file}.tmp").exists()

    def test_original_file_preserved_if_replace_fails(self, hm, tmp_path, monkeypatch):
        data_file = tmp_path / "atomic.json"
        data_file.write_text('{"old": "data"}', encoding="utf-8")
        monitor = self._monitor_with_one_listing(hm)

        monitor.data_file = str(data_file)

        def _boom(*args, **kwargs):
            raise OSError("simulated error during save")

        monkeypatch.setattr(hm.os, "replace", _boom)
        asyncio.run(monitor._save_db())

        # The existing file's contents stay intact — not truncated or emptied.
        assert data_file.read_text(encoding="utf-8") == '{"old": "data"}'
        # ... and the failure is counted as an error of the day.
        assert "simulated error during save" in monitor.today_errors["db_save"]


# ---------------------------------------------------------------------------
# Static card parsers (testable without network access)
# ---------------------------------------------------------------------------


class TestImmobilienNetCardParsing:
    HTML = """
    <li class="_98L38">
      <a class="_2BVPu" href="/immobilie/haus-graz-abc123/">
        <h2 class="_3r8AR">Sch&ouml;nes Haus in Graz</h2>
        <h4 class="D1pOB">45.000 €</h4>
      </a>
      <p class="lbEw0">Testgasse, 8010 Graz</p>
    </li>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.ImmobIlienNetScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price, location = cards[0]
        assert listing_id == "inet_haus-graz-abc123"
        assert title == "Schönes Haus in Graz"
        assert url == "https://www.immobilien.net/immobilie/haus-graz-abc123/"
        assert price == 45000.0
        assert location == "Testgasse, 8010 Graz"


class TestImmokralleCardParsing:
    HTML = """
    <li class="immo" data-id="99887">
      <a class="anzeigen_link" href="https://www.immokralle.com/x/99887">x</a>
      <h2>Haus am Land</h2>
      <div class="price">33.500 €</div>
    </li>
    """

    def test_extracts_uid_title_url_price(self, hm):
        scraper = hm.ImmokralleScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        uid, title, url, price = cards[0]
        assert uid == "99887"
        assert title == "Haus am Land"
        assert price == 33500.0

    def test_repairs_the_euro_entity_missing_its_hash(self, hm):
        # The page carries "&amp;8364;" — "&8364;" after parsing — for "€".
        html = self.HTML.replace("Haus am Land", "Haus am Land um nur &amp;8364; 33.500")
        scraper = hm.ImmokralleScraper(session=None)
        _uid, title, _url, _price = scraper._parse_cards(html)[0]
        assert title == "Haus am Land um nur € 33.500"


class TestImmoLive24CardParsing:
    HTML = """
    <div class="item">
      <table class="sTable">
        <tr><td class="custom_title">
          <h2><a alt="Haus, 2135, Kirchstetten" title="Haus, 2135, Kirchstetten"
                 href="https://at.immolive24.com/immobilien/haeuser/haeuser-kauf/haus-2135-kirchstetten-854297.html?highlight">
            <strong>Haus, 2135, Kirchstetten</strong>
          </a></h2>
        </td></tr>
        <tr class="listing_bg">
          <td class="fields" valign="top">
            <div>Kleines Einfamilienhaus mit Garten</div>
          </td>
        </tr>
        <tr class="listing_bg"><td>
          <span class="miete icon" title="Miete">Kaufpreis: <br /><span class="big">€ 64.000,00</span></span>
        </td></tr>
      </table>
    </div>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.ImmoLive24Scraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert listing_id == "il24_854297"
        assert title == "Kleines Einfamilienhaus mit Garten"
        assert (
            url
            == "https://at.immolive24.com/immobilien/haeuser/haeuser-kauf/haus-2135-kirchstetten-854297.html"
        )
        assert price == 64000.0

    def test_falls_back_to_address_when_no_teaser(self, hm):
        html = """
        <div class="item">
          <h2><a href="https://at.immolive24.com/x/haus-123.html">Haus, 1234, Ort</a></h2>
          <span class="miete">Kaufpreis: € 50.000,00</span>
        </div>
        """
        scraper = hm.ImmoLive24Scraper(session=None)
        cards = scraper._parse_cards(html)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert title == "Haus, 1234, Ort"

    def test_search_post_survives_a_dns_timeout(self, hm, monkeypatch):
        # 2026-10-28..30: the daily run's first lookup of the host timed out
        # and the source only came through in the retry pass half an hour later.
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        pages = {"post": self.HTML, "get": ""}  # page 2 is empty: the end

        class _DnsHiccupSession:
            calls = []

            def post(self, url, **kwargs):
                self.calls.append(("post", kwargs.get("data")))
                if len(self.calls) == 1:
                    return _RaisingContext(_dns_timeout("at.immolive24.com"))
                return _FakeResponse(body=pages["post"])

            def get(self, url, **kwargs):
                self.calls.append(("get", url))
                return _FakeResponse(body=pages["get"])

        session = _DnsHiccupSession()
        scraper = hm.ImmoLive24Scraper(session=session)
        listings = asyncio.run(scraper.fetch_listings())
        assert [listing.id for listing in listings] == ["il24_854297"]
        assert scraper.incomplete is False
        assert [call[0] for call in session.calls] == ["post", "post", "get"]


class TestDingDongCardParsing:
    HTML = """
    <table class="views-table cols-5 footable">
      <thead><tr><th>x</th></tr></thead>
      <tbody>
        <tr class="odd views-row-first">
          <td class="views-field views-field-field-bilder"><a href="/immobilien/mobilheim"><img /></a></td>
          <td class="views-field views-field-title">
            <h2><a href="/immobilien/mobilheim">Mobilheim</a></h2>Description text here...
          </td>
          <td class="views-field views-field-field-nutzflaeche">55 m²</td>
          <td class="views-field views-field-field-raeume">3,0</td>
          <td class="views-field views-field-field-preis active">17.000,00 €</td>
        </tr>
      </tbody>
    </table>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.DingDongScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert listing_id == "dd_mobilheim"
        assert title == "Mobilheim"
        assert url == "https://www.ding-dong.at/immobilien/mobilheim"
        assert price == 17000.0


class TestSonnbergerCardParsing:
    """sonnberger.at/immobilien — the broker's new site (since ~2026-10-28)."""

    @staticmethod
    def _card(estate_id, name, subtitle, price, status="available", label="Zu kaufen"):
        return f"""
        <article class="sb-estate-card" data-sb-estate-id="{estate_id}">
          <a class="sb-estate-card__image" href="https://sonnberger.at/immobilien/{estate_id}/">
            <span class="sb-estate-card__status sb-estate-card__status--{status}">{label}</span>
          </a>
          <div class="sb-estate-card__body">
            <p class="sb-estate-card__location">4400 Steyr</p>
            <h2 id="sb-estate-title-{estate_id}">
              <a href="https://sonnberger.at/immobilien/{estate_id}/">
                <span class="sb-estate-card__title-name">{name}</span>
                <span class="sb-estate-card__title-subtitle">{subtitle}</span>
              </a>
            </h2>
            <p class="sb-estate-card__type">Kaufen · Einfamilienhaus</p>
            <div class="sb-estate-card__facts" role="list">
              <div role="listitem"><span class="sb-estate-card__fact-label">Wohnfläche</span>
                <strong>121 m²</strong></div>
            </div>
            <div class="sb-estate-card__footer">
              <p class="sb-estate-card__price">{price}</p>
              <p class="sb-estate-card__reference">RSI-26-7206</p>
            </div>
          </div>
        </article>
        """

    @staticmethod
    def _page(cards, next_page=None):
        more = (
            f'<a class="sb-button" data-sb-load-more data-next-page="{next_page}" '
            f'href="https://sonnberger.at/immobilien/?sb_page={next_page}">Weitere</a>'
            if next_page
            else ""
        )
        return f'<div id="sb-estate-results">{"".join(cards)}</div>{more}'

    def test_extracts_id_title_url_price_location(self, hm):
        html = self._page(
            [self._card("900184", "ANPACKEN", "Sanierungshaus mit Garten", "€ 17.000")]
        )
        cards = hm.SonnbergerScraper(session=None)._parse_cards(html)
        assert cards == [
            (
                "sb_900184",
                "ANPACKEN – Sanierungshaus mit Garten",
                "https://sonnberger.at/immobilien/900184/",
                17000.0,
                "4400 Steyr",
            )
        ]

    def test_price_on_request_parses_to_zero(self, hm):
        html = self._page([self._card("65", "GRUND", "Baugrund", "Preis auf Anfrage")])
        (card,) = hm.SonnbergerScraper(session=None)._parse_cards(html)
        assert card[3] == 0.0

    def test_reserved_cards_are_left_out_but_an_offer_stays(self, hm):
        # The old site showed "Reserviert" instead of the price, so reserved
        # houses were never saved and came through once for sale again; the new
        # cards keep the price, so the status has to be read.
        html = self._page(
            [
                self._card("141", "RESERVIERT", "Haus", "€ 29.300", "reserved", "Reserviert"),
                self._card(
                    "900114", "SEENAH", "Reihenhaus", "€ 42.800", "offer", "Kaufanbot im Haus"
                ),
            ]
        )
        cards = hm.SonnbergerScraper(session=None)._parse_cards(html)
        assert [card[0] for card in cards] == ["sb_900114"]

    def test_follows_the_load_more_pages_and_drops_their_repeats(self, hm):
        # ?sb_page=N returns the first 12·N cards: every page repeats the earlier ones.
        from house_monitor.config import SONNBERGER_URL

        first = self._card("1", "EINS", "Haus", "€ 20.000")
        second = self._card("2", "ZWEI", "Haus", "€ 30.000")
        pages = {
            SONNBERGER_URL: self._page([first], next_page=2),
            "https://sonnberger.at/immobilien/?sb_page=2": self._page([first, second]),
        }

        class _PagedSession:
            requested = []

            def get(self, url, **kwargs):
                self.requested.append(url)
                return _FakeResponse(body=pages[url])

        session = _PagedSession()
        scraper = hm.SonnbergerScraper(session=session)
        listings = asyncio.run(scraper.fetch_listings())
        assert [listing.id for listing in listings] == ["sb_1", "sb_2"]
        assert all(listing.location == "4400 Steyr" for listing in listings)
        assert session.requested == list(pages)
        assert scraper.incomplete is False

    def test_search_filters_houses_for_sale_in_the_price_range(self):
        from house_monitor.config import (
            EUR_PRICE_FROM,
            EUR_PRICE_TO,
            SONNBERGER_PROBE_URL,
            SONNBERGER_URL,
        )

        assert "sb_property_category=haus" in SONNBERGER_URL
        assert "sb_transaction=buy" in SONNBERGER_URL
        assert f"sb_price_min={EUR_PRICE_FROM}" in SONNBERGER_URL
        assert f"sb_price_max={EUR_PRICE_TO}" in SONNBERGER_URL
        # The probe is the same search without the price range.
        assert "sb_price" not in SONNBERGER_PROBE_URL
        assert SONNBERGER_URL.startswith(SONNBERGER_PROBE_URL)


class TestLystioApiParsing:
    """Lystio's search API (POST https://api.lystio.at/tenement/search)."""

    DATA = {
        "res": [
            {
                "id": 299151,
                "title": "Ferienhaus am Sulmsee",
                "zip": "8430",
                "city": "Leibnitz",
                "address": "Testgasse ",
                "rentDisplay": [28000, 28000, False],
                # The per-m² figure must never be read as the price.
                "rentPerDisplay": [933.33, 933.33, True],
                "pathSegments": ["kaufen", "haus", "steiermark", "leibnitz"],
            },
            {
                "id": 197129,
                "title": "",
                "projectTitle": "Lager in 1100 Wien",
                "rentDisplay": [45000, 45000, False],
                "pathSegments": ["kaufen", "gewerbe", "wien", "favoriten"],
            },
            {"id": 5, "title": "Preis auf Anfrage", "rentDisplay": [None, None, False]},
        ],
        "paging": {"pageCount": 1},
    }

    def test_extracts_id_title_url_price(self, hm):
        cards = hm.LystioScraper(session=None)._parse_items(self.DATA)
        assert cards == [
            (
                "lys_299151",
                "Ferienhaus am Sulmsee",
                "https://lystio.at/kaufen/haus/steiermark/leibnitz/299151",
                28000.0,
                "8430 Leibnitz, Testgasse",
            ),
            (
                "lys_197129",
                "Lager in 1100 Wien",
                "https://lystio.at/kaufen/gewerbe/wien/favoriten/197129",
                45000.0,
                "",
            ),
            ("lys_5", "Preis auf Anfrage", "https://lystio.at", 0.0, ""),
        ]

    def test_project_card_reports_each_matched_unit(self, hm):
        # The project's own page shows every unit's price ("€7K - 643K"), so the
        # card's min price must not go out with the project's link — each unit
        # that matched the search is a listing with its own price and page.
        data = {
            "res": [
                {
                    "id": 4101,
                    "title": "Neubauprojekt im Grünen",
                    "unitType": "multiple",
                    "zip": "1210",
                    "city": "Wien",
                    "rentDisplay": [6500, 8500, False],
                    "pathSegments": ["kaufen", "wohnung", "wien", "floridsdorf-1210"],
                    "tenements": [
                        {
                            "id": 4102,
                            "rent": 8500,
                            "title": "Neubauprojekt im Grünen",
                            "pathSegments": ["kaufen", "gewerbe", "wien", "floridsdorf-1210"],
                        },
                        {"id": 4103, "rent": 6500, "title": ""},
                    ],
                },
            ],
        }
        cards = hm.LystioScraper(session=None)._parse_items(data)
        assert cards == [
            (
                "lys_4102",
                "Neubauprojekt im Grünen",
                "https://lystio.at/kaufen/gewerbe/wien/floridsdorf-1210/4102",
                8500.0,
                "1210 Wien",
            ),
            # Missing unit title / path fall back to the project card's; the
            # units share the project's address.
            (
                "lys_4103",
                "Neubauprojekt im Grünen",
                "https://lystio.at/kaufen/wohnung/wien/floridsdorf-1210/4103",
                6500.0,
                "1210 Wien",
            ),
        ]

    def test_pages_until_page_count(self, hm):
        def _page(n):
            item = {"id": n, "title": f"Haus {n}", "rentDisplay": [30000, 30000, False]}
            return json.dumps(
                {"res": [item], "paging": {"pageCount": 2, "page": n, "cardCount": 2}}
            )

        class _ApiSession:
            def __init__(self):
                self.pages = []

            def post(self, url, json=None, **kwargs):
                self.pages.append(json["paging"]["page"])
                return _FakeResponse(body=_page(json["paging"]["page"]))

        session = _ApiSession()
        scraper = hm.LystioScraper(session=session)
        listings = asyncio.run(scraper.fetch_listings())
        assert session.pages == [1, 2]
        assert [listing.id for listing in listings] == ["lys_1", "lys_2"]
        assert scraper.coverage == (2, 2)


class TestAlleImmobilienApiParsing:
    """alleimmobilien.at's search API (POST https://api.alleimmobilien.at/search/propileya)."""

    DATA = {
        "numFound": 4,
        "objects": [
            {
                "id": -1000001,
                "title": "Ferienhaus am Teich ",
                "slug": "Ferienhaus-am-Teich",
                "postcode": "9999",
                "place": "Musterstadt",
                "address": "Musterweg ",
                "prices": {"sellPrice": "28.000 €", "sellPriceNumeric": 28000.0},
            },
            {
                # Positive ids exist too; most ads give no street.
                "id": 1000002,
                "title": "Mobilheim auf Pachtgrund",
                "slug": "Mobilheim-auf-Pachtgrund",
                "postcode": "8888",
                "place": "Nachbarort",
                "address": None,
                "prices": {"sellPriceNumeric": 15000.0},
            },
            {
                "id": -1000003,
                "title": "Musterhaus",
                "slug": "Musterhaus",
                "imageList": [{"imageFullUrl": "a.jpg"}, {"imageFullUrl": "b.jpg"}],
                "postcode": None,
                "place": "Anderswo",
                "prices": {"sellPrice": "Preis auf Anfrage", "sellPriceNumeric": None},
            },
            {"title": "no id"},
        ],
    }

    def test_extracts_id_title_url_price_location_pictures(self, hm):
        cards = hm.AlleImmobilienScraper(session=None)._parse_items(self.DATA)
        assert cards == [
            (
                "alle_-1000001",
                "Ferienhaus am Teich",
                "https://alleimmobilien.at/housing/Ferienhaus-am-Teich__-1000001",
                28000.0,
                "9999 Musterstadt, Musterweg",
                None,  # no picture list in the item: unknown, not 0
            ),
            (
                "alle_1000002",
                "Mobilheim auf Pachtgrund",
                "https://alleimmobilien.at/housing/Mobilheim-auf-Pachtgrund__1000002",
                15000.0,
                "8888 Nachbarort",
                None,
            ),
            (
                "alle_-1000003",
                "Musterhaus",
                "https://alleimmobilien.at/housing/Musterhaus__-1000003",
                0.0,  # "Preis auf Anfrage": dropped by fetch_listings
                "Anderswo",
                2,
            ),
        ]

    def test_searches_houses_and_special_objects_without_the_equipment_filter(self):
        from house_monitor.config import (
            ALLEIMMOBILIEN_PROBE_SEARCH,
            ALLEIMMOBILIEN_SEARCH,
            EUR_PRICE_FROM,
            EUR_PRICE_TO,
        )

        assert ALLEIMMOBILIEN_SEARCH["categories"] == ["8", "47"]  # Haus, Sonderobjekt
        assert ALLEIMMOBILIEN_SEARCH["countries"] == ["AT"]
        assert ALLEIMMOBILIEN_SEARCH["offerType"] == "SELL"
        assert (ALLEIMMOBILIEN_SEARCH["priceFrom"], ALLEIMMOBILIEN_SEARCH["priceTo"]) == (
            EUR_PRICE_FROM,
            EUR_PRICE_TO,
        )
        # The page's equipment checkboxes keep only ads whose broker ticked a
        # chosen feature — most tick none.
        assert not ALLEIMMOBILIEN_SEARCH.get("customEquips")
        # The probe is the same search without the price range.
        assert "priceFrom" not in ALLEIMMOBILIEN_PROBE_SEARCH
        assert "priceTo" not in ALLEIMMOBILIEN_PROBE_SEARCH
        assert {
            **ALLEIMMOBILIEN_PROBE_SEARCH,
            "priceFrom": EUR_PRICE_FROM,
            "priceTo": EUR_PRICE_TO,
        } == ALLEIMMOBILIEN_SEARCH

    class _ApiSession:
        """Answers each search with the page `pages[index]` (or an empty one)."""

        # post() takes the body as `json`, which shadows the module there.
        _dumps = staticmethod(json.dumps)

        def __init__(self, pages, num_found):
            self.pages = pages
            self.num_found = num_found
            self.bodies = []

        def post(self, url, json=None, **kwargs):
            self.bodies.append(json)
            index = json["currentPageIndex"]
            objects = self.pages[index] if index < len(self.pages) else []
            body = {"objects": objects}
            if self.num_found is not None:
                body["numFound"] = self.num_found
            return _FakeResponse(body=self._dumps(body))

    @staticmethod
    def _item(n, price=30000.0):
        return {
            "id": -n,
            "title": f"Haus {n}",
            "slug": f"Haus-{n}",
            "postcode": "9999",
            "place": "Musterstadt",
            "prices": {"sellPriceNumeric": price},
        }

    def test_pages_until_the_sites_total(self, hm, monkeypatch):
        from house_monitor.scrapers import alleimmobilien

        monkeypatch.setattr(alleimmobilien, "ALLEIMMOBILIEN_PAGE_SIZE", 2)
        session = self._ApiSession(
            [[self._item(1), self._item(2, price=None)], [self._item(3, price=99_000_000.0)]],
            num_found=3,
        )
        scraper = hm.AlleImmobilienScraper(session=session)
        listings = asyncio.run(scraper.fetch_listings())
        assert [body["currentPageIndex"] for body in session.bodies] == [0, 1]  # 0-indexed
        assert all(body["itemsPerPage"] == 2 for body in session.bodies)
        assert session.bodies[0]["categories"] == ["8", "47"]
        # Unpriced and out-of-range items are dropped; the address comes along.
        assert [(listing.id, listing.location) for listing in listings] == [
            ("alle_-1", "9999 Musterstadt")
        ]
        assert listings[0].source == "alleimmobilien.at"
        assert scraper.coverage == (3, 3)  # (received, the site's own total)
        assert scraper.incomplete is False

    def test_a_short_page_is_the_last(self, hm, monkeypatch):
        from house_monitor.scrapers import alleimmobilien

        monkeypatch.setattr(alleimmobilien, "ALLEIMMOBILIEN_PAGE_SIZE", 2)
        # The total says more, but a short page means the end.
        session = self._ApiSession([[self._item(1)]], num_found=5)
        scraper = hm.AlleImmobilienScraper(session=session)
        asyncio.run(scraper.fetch_listings())
        assert [body["currentPageIndex"] for body in session.bodies] == [0]
        assert scraper.coverage == (1, 5)  # reported to the daily coverage check

    def test_a_page_with_nothing_new_ends_the_loop(self, hm, monkeypatch):
        from house_monitor.scrapers import alleimmobilien

        monkeypatch.setattr(alleimmobilien, "ALLEIMMOBILIEN_PAGE_SIZE", 2)
        # A server that ignores the page index and gives no total.
        full = [self._item(1), self._item(2)]
        session = self._ApiSession([full, full, full, full], num_found=None)
        listings = asyncio.run(hm.AlleImmobilienScraper(session=session).fetch_listings())
        assert [body["currentPageIndex"] for body in session.bodies] == [0, 1]
        assert [listing.id for listing in listings] == ["alle_-1", "alle_-2"]


class TestHegerRealCardParsing:
    # Mirrors the real hegerreal.at (Justimmo) list markup: a div.realty-wrapper
    # per listing, title in h3 > a (href="/objekt/<id>?from=..."), and a
    # short-info <li> list where one li holds the area and another the price,
    # each split into a .list-item-desc label + .list-item-value.
    HTML = """
    <div class="realty-wrapper w-100">
      <div class="text-cell">
        <h3 class="mt-0 mb-1">
          <a href="/objekt/17035357?from=899260" title="Immobilie im Detail">EINFAMILIENHAUS - ECKGRUNDSTÜCK</a>
        </h3>
        <ul class="short-info">
          <li class="info-rooms"><span class="list-item-desc">Zimmer</span><span class="list-item-value">4</span></li>
          <li class="info-area"><span class="list-item-desc">Fläche</span><span class="list-item-value">ca. 120,00 m<sup>2</sup></span></li>
          <li class="info-price"><span class="list-item-desc">Kaufpreis</span><span class="list-item-value">349.000,00&nbsp;€</span></li>
        </ul>
      </div>
    </div>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.HegerRealScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert listing_id == "heger_17035357"
        assert title == "EINFAMILIENHAUS - ECKGRUNDSTÜCK"
        assert url == "/objekt/17035357?from=899260"
        # Must read the Kaufpreis li, not the area li that also carries digits.
        assert price == 349000.0

    def test_rental_without_kaufpreis_parses_to_zero(self, hm):
        # Rentals show a "Miete" row instead of "Kaufpreis" -> no price -> 0.0,
        # which the caller's price==0 filter drops.
        html = """
        <div class="realty-wrapper">
          <h3><a href="/objekt/17208961?from=899260">2 ZIMMER - LOGGIA</a></h3>
          <ul class="short-info">
            <li><span class="list-item-desc">Miete</span><span class="list-item-value">799,00&nbsp;€</span></li>
          </ul>
        </div>
        """
        scraper = hm.HegerRealScraper(session=None)
        cards = scraper._parse_cards(html)
        assert len(cards) == 1
        assert cards[0][3] == 0.0

    def test_empty_page_yields_no_cards(self, hm):
        scraper = hm.HegerRealScraper(session=None)
        assert scraper._parse_cards("<div class='container'></div>") == []


class TestHeuteCardParsing:
    # Mirrors the real heute.at/immobilien list markup: one <a> per listing,
    # the address and an h5 title, then value/label pairs where the area comes
    # BEFORE the price — so the price has to be picked by its "Kaufpreis" label.
    @staticmethod
    def _card(object_id, title, data, address="9999 Musterstadt"):
        values = "".join(
            f'<div class="float-start me-3"><strong class="mn--realty-data-value">{value}'
            f'</strong><br/><small class="mn--realty-data-label">{label}</small></div>'
            for value, label in data
        )
        return f"""
        <a class="realty mn--realty-row" href="/immobilien/de/immobilie/slug/{object_id}">
          <div class="mn--realty-col-data">
            <div class="my-3">
              <div class="mn--realty-address">{address}</div>
              <h5 class="mn--realty-title" title="{title}">
                {title}
              </h5>
            </div>
            <div class="clearfix mb-3 mb-md-0">{values}</div>
          </div>
        </a>
        <div id="ad-inside-full-pos2" class="mb-3"></div>
        """

    def test_extracts_id_title_url_price_and_address(self, hm):
        html = self._card(
            "OBGC0001",
            "Kleines Haus mit Garten",
            [("52 m<sup>2</sup>", "Wohnfläche"), ("3", "Zimmer"), ("€\xa056.000,00", "Kaufpreis")],
        )
        scraper = hm.HeuteScraper(session=None)
        assert scraper._parse_cards(html) == [
            (
                "heute_OBGC0001",
                "Kleines Haus mit Garten",
                "https://www.heute.at/immobilien/de/immobilie/slug/OBGC0001",
                56000.0,  # the Kaufpreis value, not the 52 m² before it
                "9999 Musterstadt",
            )
        ]

    def test_card_without_kaufpreis_parses_to_zero(self, hm):
        html = self._card("OBGC0002", "Lager", [("120 m<sup>2</sup>", "Nutzfläche")])
        scraper = hm.HeuteScraper(session=None)
        assert scraper._parse_cards(html)[0][3] == 0.0

    def test_empty_page_yields_no_cards(self, hm):
        scraper = hm.HeuteScraper(session=None)
        assert scraper._parse_cards("<div class='container'></div>") == []

    def test_search_and_probe_are_limited_to_the_austrian_states(self):
        # heute.at also lists ads abroad; the location filter keeps the nine
        # federal states only — in the probe too, so it checks the same search.
        from urllib.parse import parse_qs, urlsplit

        from house_monitor.config import HEUTE_PROBE_URL, HEUTE_URL

        states = {
            "f_Burgenland",
            "f_Kärnten",
            "f_Niederösterreich",
            "f_Oberösterreich",
            "f_Salzburg",
            "f_Steiermark",
            "f_Tirol",
            "f_Vorarlberg",
            "f_Wien",
        }
        for url in (HEUTE_URL, HEUTE_PROBE_URL):
            query = parse_qs(urlsplit(url).query)
            assert set(query["f[location_or_id][]"]) == states

    def test_pages_until_404_and_filters_by_price(self, hm, monkeypatch):
        async def _no_sleep(delay):
            return None

        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        page_1 = self._card("OBGC0003", "Platzhalter", [("€\xa01,00", "Kaufpreis")]) + self._card(
            "OBGC0004", "Mobilheim am See", [("€\xa019.000,00", "Kaufpreis")]
        )
        page_2 = self._card("OBGC0005", "Bungalow", [("€\xa065.000,00", "Kaufpreis")])

        class _PagedSession:
            def __init__(self):
                self.urls = []

            def get(self, url, **kwargs):
                self.urls.append(url)
                pages = {"p=1": page_1, "p=2": page_2}
                body = pages.get(url.rsplit("&", 1)[-1])
                return _FakeResponse(status=200 if body else 404, body=body or "")

        session = _PagedSession()
        scraper = hm.HeuteScraper(session=session)
        listings = asyncio.run(scraper.fetch_listings())
        assert [u.rsplit("&", 1)[-1] for u in session.urls] == ["p=1", "p=2", "p=3"]
        # The 1 € placeholder ad is dropped by the client-side EUR_PRICE_FROM filter.
        assert [listing.id for listing in listings] == ["heute_OBGC0004", "heute_OBGC0005"]
        assert listings[0].location == "9999 Musterstadt"
        assert scraper.incomplete is False


class TestImmoScout24CardParsing:
    HTML = """
    <ol data-testid="results-items">
      <li>
        <a href="/expose/12345678">
          <h2>Nice house</h2>
          <address class="Address-address-N8V">Testgasse, 8010 Graz</address>
          <ul class="PriceKeyFacts">
            <li>65.000 €</li>
          </ul>
        </a>
      </li>
    </ol>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.ImmoScout24Scraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price, location = cards[0]
        assert listing_id == "is24_12345678"
        assert title == "Nice house"
        assert url == "https://www.immobilienscout24.at/expose/12345678"
        assert price == 65000
        assert location == "Testgasse, 8010 Graz"

    # The markup since the ~2026-08 redesign (trimmed from a live page): the
    # price facts are <li class="PriceKeyFact-…"> with no "PriceKeyFacts" <ul>.
    # The old selector read no price from any card, so every listing was
    # dropped as price=0 for weeks.
    HTML_2026 = """
    <ol data-testid="results-items">
      <li class="ListingCard-listing-card-X9D">
        <a href="/expose/69f0d0744631ea0b033b5119"><h2>Mobilheim am See</h2>
          <ul class="FlexBox-flexbox-X4q">
            <li class="PriceKeyFact-price-key-fact-UBF FlexBox-flexbox-X4q">
              <span class="Text-font-weight--bold-MjP">10.000 €</span></li>
          </ul></a>
      </li>
      <li class="AdSlot-ad-slot-1Qx"></li>
      <li class="ListingCard-listing-card-X9D">
        <a href="/expose/6ac8c8730fef2ebeab6c7030"><h2>Einfamilienhaus</h2>
          <ul class="FlexBox-flexbox-X4q">
            <li class="PriceKeyFact-price-key-fact-UBF"><span>ab 201,19 €/m²</span></li>
            <li class="PriceKeyFact-price-key-fact-UBF"><span>ab 16.900 €</span></li>
          </ul></a>
      </li>
      <li class="ListingCard-listing-card-X9D">
        <a href="/expose/6a7c61bc51295b3defb5c154"><h2>Besichtigung am Mittwoch</h2>
          <ul><li class="PriceKeyFact-price-key-fact-UBF">
            <span>29.000 €</span> <span>statt 35.000 €</span> <span>-17%</span></li></ul></a>
      </li>
    </ol>
    """

    def test_current_markup_prices_are_read(self, hm):
        cards = hm.ImmoScout24Scraper(session=None)._parse_cards(self.HTML_2026)
        # The ad slot (no link) is skipped; the €/m² fact never wins over the
        # total price; a discounted price reads the current one, not the old.
        assert [(c[0], c[3]) for c in cards] == [
            ("is24_69f0d0744631ea0b033b5119", 10000.0),
            ("is24_6ac8c8730fef2ebeab6c7030", 16900.0),
            ("is24_6a7c61bc51295b3defb5c154", 29000.0),
        ]


class TestDibeoApiParsing:
    """Dibeo's JSON API (GET /api/realEstate/list, Spring-style pages)."""

    DATA = {
        "content": [
            {
                "id": 2290001,
                "title": "Kleines Bauernhaus",
                "minPrice": 70000.0,
                "maxPrice": 70000.0,
            },
            {"id": 2290000, "title": "Grund", "minPrice": 95.0, "pricePerSqMeter": True},
            {"id": 2280000, "title": "Preis auf Anfrage", "minPrice": None},
        ],
        "last": True,
    }

    def test_extracts_id_title_url_price(self, hm):
        cards = hm.DibeoScraper(session=None)._parse_items(self.DATA)
        # A per-m² figure is skipped; a missing price parses as 0.0 (dropped
        # later by the price filter).
        assert cards == [
            ("dibeo_2290001", "Kleines Bauernhaus", "https://www.dibeo.at/expose/2290001", 70000.0),
            ("dibeo_2280000", "Preis auf Anfrage", "https://www.dibeo.at/expose/2280000", 0.0),
        ]

    def test_pages_until_the_last_flag(self, hm):
        def _page(number, last):
            item = {"id": 100 + number, "title": f"Haus {number}", "minPrice": 30000.0}
            return json.dumps({"content": [item], "last": last, "totalElements": 2})

        class _PagedSession:
            def __init__(self):
                self.pages = []

            def get(self, url, params=None, **kwargs):
                self.pages.append(params["page"])
                return _FakeResponse(body=_page(int(params["page"]), params["page"] == "1"))

        session = _PagedSession()
        scraper = hm.DibeoScraper(session=session)
        listings = asyncio.run(scraper.fetch_listings())
        assert session.pages == ["0", "1"]
        assert [listing.id for listing in listings] == ["dibeo_100", "dibeo_101"]
        assert scraper.coverage == (2, 2)  # (received, the site's own total)


class TestFindMyHomeCardParsing:
    HTML = """
    <div class="col-xs-12 col-sm-9">
      <h3 class="obj_list"><a href="/5549779">Sonniges Haus mit Garten</a></h3>
      <div class="col-xs-4">Kauf: 30.000,- €</div>
    </div>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.FindMyHomeScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert listing_id == "fmh_5549779"
        assert title == "Sonniges Haus mit Garten"
        assert url == "https://www.findmyhome.at/5549779"
        assert price == 30000


class TestWohnnetCardParsing:
    HTML = """
    <a data-id="778899" data-title="Haus am See" href="/immobilien/haus-778899">
      <i class="fas fa-map-marker-alt"></i> Kärnten
      <div class="col text-right text-nowrap">
        <b style="font-size: x-large">120.000 €</b>
      </div>
    </a>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.WohnnetScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert listing_id == "wn_778899"
        assert title == "Haus am See"
        assert url == "https://www.wohnnet.at/immobilien/haus-778899"
        assert price == 120000.0

    def test_german_location_is_excluded(self, hm):
        html = """
        <a data-id="1" data-title="Haus" href="/x">
          <i class="fas fa-map-marker-alt"></i> Deutschland
          <div class="col text-right text-nowrap"><b style="font-size: x-large">1 €</b></div>
        </a>
        """
        scraper = hm.WohnnetScraper(session=None)
        cards = scraper._parse_cards(html)
        assert cards == []


class TestDerStandardCardParsing:
    # The markup since 2026-10-21: the link sits in the title, and the
    # footer's area item comes before the price.
    HTML = """
    <li class="sc-listing-card sc-listing-card-default">
      <a class="ResultItemImageSlider-module-scss-module__x__imageSliderLink"
         href="/detail/12345678"></a>
      <h2 class="sc-listing-card-title sc-listing-card-title-default" title="Haus in Villach">
        <a class="sc-listing-card-title-stretched-link" href="/detail/12345678">Haus in Villach</a>
      </h2>
      <span class="property-address"><span class="property-address-zip-city">9500 Villach<!-- -->,
        </span><span class="property-address-rest">Testgasse</span></span>
      <span class="PropertyPrice-module-scss-module__x__propertyPrice">€&nbsp;189.000</span>
      <div class="sc-listing-card-footer">
        <div class="sc-listing-card-footer-item sc-listing-card-footer-item-default">31 m²</div>
        <div class="sc-listing-card-footer-item sc-listing-card-footer-item-main">€&nbsp;189.000</div>
      </div>
    </li>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.DerStandardScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price, location = cards[0]
        assert listing_id == "ds_12345678"
        assert title == "Haus in Villach"
        assert url == "https://immobilien.derstandard.at/detail/12345678"
        assert price == 189000.0
        assert location == "9500 Villach , Testgasse"

    def test_falls_back_to_the_price_next_to_the_address(self, hm):
        html = self.HTML.replace("sc-listing-card-footer-item-main", "")
        price = hm.DerStandardScraper(session=None)._parse_cards(html)[0][3]
        assert price == 189000.0

    def test_skips_a_card_without_a_title_link(self, hm):
        html = self.HTML.replace(
            '<a class="sc-listing-card-title-stretched-link" href="/detail/12345678">'
            "Haus in Villach</a>",
            "Haus in Villach",
        )
        assert "stretched-link" not in html
        assert hm.DerStandardScraper(session=None)._parse_cards(html) == []


class TestRaiffeisenCardParsing:
    HTML = """
    <div class="bg-white flex flex-col relative group">
      <a href="/en/properties/buy/0001009858" title="Haus am Land"></a>
      <h4>Haus am Land</h4>
      <dl>
        <dt>Purchase price</dt>
        <dd>250.000,00 €</dd>
      </dl>
    </div>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.RaiffeisenScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert listing_id == "ri_0001009858"
        assert title == "Haus am Land"
        assert url == "https://www.raiffeisen-immobilien.at/en/properties/buy/0001009858"
        assert price == 250000.0


class TestImmiCardParsing:
    HTML = """
    <section class="teasers">
      <article class="teaser" id="immo_7-5542219">
        <h2><a href="/immobilien/haus-am-land"><span>Haus am Land</span></a></h2>
        <div class="description"><h3>Gemütliches Haus</h3></div>
        <div class="infos"><div><strong>€ 60.000</strong></div></div>
      </article>
    </section>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.ImmiScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert listing_id == "immi_immo_7-5542219"
        assert title == "Gemütliches Haus"
        assert url == "https://immi.at/immobilien/haus-am-land"
        assert price == 60000.0


class TestBazarItemParsing:
    def test_extracts_id_title_url_price(self, hm):
        data = {
            "content": [
                {
                    "id": 5551,
                    "common": {"title": "Nice house", "price": {"price": 45000}},
                    "path": "/immobilien/haus-5551",
                }
            ]
        }
        scraper = hm.BazarScraper(session=None)
        items = scraper._parse_items(data)
        assert len(items) == 1
        listing_id, title, url, price = items[0]
        assert listing_id == "bazar_5551"
        assert title == "Nice house"
        assert url == "https://www.bazar.at/immobilien/haus-5551"
        assert price == 45000.0

    def test_dibeo_url_normalized_to_expose_format(self, hm):
        data = {
            "content": [
                {
                    "id": 999,
                    "common": {"title": "X", "price": {"price": 30000}},
                    "path": "https://www.dibeo.at/expose/12345678?utm=1",
                }
            ]
        }
        scraper = hm.BazarScraper(session=None)
        items = scraper._parse_items(data)
        assert items[0][2] == "https://www.dibeo.at/expose/12345678"


class TestGoldgrubeCardParsing:
    HTML = """
    <article id="778899" class="twelvecol-xs-nm">
      <a class="detaillink" href="/immobilie/haus-778899">Details</a>
      <h3 class="twelvecol-xs">Gemütliches Landhaus</h3>
      <span class="price">€ 139.000,00</span>
    </article>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.GoldgrubeScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert listing_id == "gg_778899"
        assert title == "Gemütliches Landhaus"
        assert url == "https://www.goldgrube.at/immobilie/haus-778899"
        assert price == 139000.0


class TestOhneMaklerCardParsing:
    HTML = """
    <div id="bookmark_334455">
      <a href="/immobilie/334455/">Details</a>
      <h4>Haus mit Garten</h4>
      <span class="font-semibold text-primary-500">89.000 €</span>
    </div>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.OhneMaklerScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price = cards[0]
        assert listing_id == "om_334455"
        assert title == "Haus mit Garten"
        assert url == "https://www.ohne-makler.at/immobilie/334455/"
        assert price == 89000.0


class TestImmodirektCardParsing:
    HTML = """
    <section class="_98L38">
      <a href="/immobilie/8010-graz/haus-mit-garten-abcdef0123456789abcdef01/">
        <h2 class="_2jNcY">Haus mit Garten</h2>
      </a>
      <p class="_1FDvH"><span>8010<!-- --></span><span>Graz</span><span>,<!-- --> Testgasse</span></p>
      <div class="_1-CSS">
        <span class="_1xxDl">Kaufpreis</span>
        <span class="_2Pe1d">185.000,00</span>
      </div>
    </section>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.ImmodirektScraper(session=None)
        cards = scraper._parse_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price, location = cards[0]
        assert listing_id == "imd_abcdef0123456789abcdef01"
        assert title == "Haus mit Garten"
        assert (
            url
            == "https://www.immodirekt.at/immobilie/8010-graz/haus-mit-garten-abcdef0123456789abcdef01/"
        )
        assert price == 185000.0
        assert location == "8010 Graz, Testgasse"


class TestImmobilienDeApiParsing:
    """The site's public REST API (POST /api/rest/estates/search)."""

    DATA = {
        "items": [
            {
                "legacyId": 10053073,
                "title": "Charmantes Einfamilienhaus",
                "purchasePrice": "16900.00",
                "country": "at",
            },
            {"legacyId": 10053366, "title": "Landhaus", "purchasePrice": None, "country": "at"},
            {
                "legacyId": 9604844,
                "title": "Apartment",
                "purchasePrice": "63000.00",
                "country": "es",
            },
        ],
        "nextCursor": None,
    }

    def test_extracts_id_title_url_price(self, hm):
        cards = hm.ImmobilienDeScraper(session=None)._parse_items(self.DATA)
        # Price on request -> 0.0 (dropped later by the price filter); the
        # non-Austrian item is skipped.
        assert cards == [
            (
                "imde_10053073",
                "Charmantes Einfamilienhaus",
                "https://www.immobilien.de/expose/10053073",
                16900.0,
            ),
            ("imde_10053366", "Landhaus", "https://www.immobilien.de/expose/10053366", 0.0),
        ]

    def test_follows_the_cursor_and_echoes_the_csrf_cookie(self, hm):
        class _Cookie:
            key, value = "csrf-token", "tok123"

        def _page(legacy_id, title, price, next_cursor):
            item = {"legacyId": legacy_id, "title": title, "purchasePrice": price, "country": "at"}
            return json.dumps({"items": [item], "nextCursor": next_cursor, "total": 2})

        pages = {None: _page(1, "A", "20000", "c2"), "c2": _page(2, "B", "30000", None)}

        class _ApiSession:
            cookie_jar = [_Cookie()]

            def __init__(self):
                self.bodies, self.headers = [], []

            def get(self, url, **kwargs):
                return _FakeResponse(body="{}")

            def post(self, url, json=None, headers=None, **kwargs):
                self.bodies.append(dict(json))
                self.headers.append(headers)
                return _FakeResponse(body=pages[json.get("cursor")])

        session = _ApiSession()
        scraper = hm.ImmobilienDeScraper(session=session)
        listings = asyncio.run(scraper.fetch_listings())
        assert [listing.id for listing in listings] == ["imde_1", "imde_2"]
        assert [b.get("cursor") for b in session.bodies] == [None, "c2"]
        assert all(h == {"x-csrf-token": "tok123"} for h in session.headers)
        assert scraper.incomplete is False
        assert session.bodies[0]["count"] is True  # asks the API for its total
        assert scraper.coverage == (2, 2)


class TestFindheimCardParsing:
    """The 2026-10-31 markup: a div.group with a photo link and a text link."""

    @staticmethod
    def _card(slug, title, price, heading="Haus kaufen in 7522 Strem"):
        href = f"/de/immobilie/{slug}"
        return f"""
        <div class="group flex flex-col gap-3">
          <div class="relative overflow-hidden rounded-2xl bg-gray-100 aspect-4/3">
            <a class="isolate block size-full" href="{href}"><img alt=""/></a>
            <span class="group size-9 rounded-full" title="Immobilie merken"></span>
          </div>
          <a class="flex-1 flex flex-col gap-1 min-w-0 text-gray-900" href="{href}">
            <p class="text-2xl font-bold tracking-tight tabular-nums">{price}</p>
            <p class="font-medium tabular-nums">2 Zimmer · 40 m² · Grund 291 m²</p>
            <h2>{heading}</h2>
            <p class="text-sm text-gray-600 truncate">{title}</p>
          </a>
        </div>
        """

    def test_extracts_id_title_url_price_location(self, hm):
        html = self._card("haus-mit-garten-abcd1234", "Haus mit Garten", "€ 59.999")
        cards = hm.FindheimScraper(session=None)._parse_cards(html)
        assert cards == [
            (
                "fh_abcd1234",
                "Haus mit Garten",
                "https://findheim.at/de/immobilie/haus-mit-garten-abcd1234",
                59999.0,
                "7522 Strem",
            )
        ]

    def test_the_price_is_not_read_from_the_title(self, hm):
        # Titles can carry a price of their own ("… um nur € 21.900,-").
        html = self._card("ferienhaus-590a47ae", "Ferienhaus um nur € 19.900,-", "€ 21.900")
        (card,) = hm.FindheimScraper(session=None)._parse_cards(html)
        assert card[3] == 21900.0

    def test_an_ad_without_an_address_gets_no_location(self, hm):
        html = self._card("efh-12345678", "EFH", "€ 55.000", heading="Haus kaufen in keine Angabe")
        (card,) = hm.FindheimScraper(session=None)._parse_cards(html)
        assert card[4] == ""
        html = self._card(
            "kraftplatz-ead4a1ad",
            "Kraftplatz",
            "€ 59.000",
            heading="Freizeitimmobilie kaufen in 4232 Hagenberg im Mühlkreis",
        )
        (card,) = hm.FindheimScraper(session=None)._parse_cards(html)
        assert card[4] == "4232 Hagenberg im Mühlkreis"

    def test_a_block_wrapping_several_listings_is_not_a_card(self, hm):
        cards = self._card("eins-11111111", "Eins", "€ 10.000") + self._card(
            "zwei-22222222", "Zwei", "€ 20.000"
        )
        html = f'<div class="group">{cards}</div>'
        parsed = hm.FindheimScraper(session=None)._parse_cards(html)
        assert [card[0] for card in parsed] == ["fh_11111111", "fh_22222222"]

    def test_promoted_cards_are_skipped(self, hm):
        html = self._card("werbung-33333333?utm_medium=advertisement", "Werbung", "€ 1.000")
        assert hm.FindheimScraper(session=None)._parse_cards(html) == []


class TestWillhabenJsonAdvertParsing:
    def test_extracts_id_title_url_price(self, hm):
        adverts = [
            {
                "id": 123456789,
                "description": "Charmantes Haus",
                "advertStatus": {"statusId": "active"},
                "attributes": {
                    "attribute": [
                        {
                            "name": "URL_SLUG",
                            "values": ["/iad/immobilien/d/haus-kaufen/wien/haus-123456789/"],
                        },
                        {"name": "PRICE", "values": ["45000"]},
                        {"name": "POSTCODE", "values": ["1220"]},
                        {"name": "LOCATION", "values": ["Wien, 22. Bezirk, Donaustadt"]},
                        {"name": "ADDRESS", "values": ["Testgasse"]},
                    ]
                },
            }
        ]
        scraper = hm.WillhabenScraper(session=None)
        results = scraper._parse_json_adverts(adverts)
        assert len(results) == 1
        listing_id, title, url, price, location = results[0]
        assert listing_id == "wh_123456789"
        assert title == "Charmantes Haus"
        assert url == "https://www.willhaben.at/iad/immobilien/d/haus-kaufen/wien/haus-123456789/"
        assert price == 45000.0
        assert location == "1220 Wien, 22. Bezirk, Donaustadt, Testgasse"

    @staticmethod
    def _advert(price, display, area):
        return {
            "id": 1,
            "description": "Wochenendhaus",
            "attributes": {
                "attribute": [
                    {"name": "URL_SLUG", "values": ["/iad/x"]},
                    {"name": "PRICE", "values": [price]},
                    {"name": "PRICE_FOR_DISPLAY", "values": [display]},
                    {"name": "ESTATE_SIZE", "values": [area]},
                    {"name": "PRICE/SQUARE_METER", "values": ["950"]},
                ]
            },
        }

    def test_total_price_of_an_ad_with_an_area_is_kept(self, hm):
        # Regression: the old "price × area > EUR_PRICE_TO => per-m² price"
        # guess dropped this real 19 000 € / 20 m² ad (and ~149 others a day).
        scraper = hm.WillhabenScraper(session=None)
        results = scraper._parse_json_adverts([self._advert("19000", "€ 19.000", "20")])
        assert [r[3] for r in results] == [19000.0]

    def test_explicit_per_square_meter_display_price_is_excluded(self, hm):
        scraper = hm.WillhabenScraper(session=None)
        assert scraper._parse_json_adverts([self._advert("6700", "€ 6.700/m²", "15")]) == []

    def test_foreign_listing_is_excluded(self, hm):
        adverts = [
            {
                "id": 2,
                "description": "Haus im Ausland",
                "attributes": {
                    "attribute": [
                        {"name": "URL_SLUG", "values": ["/iad/immobilien/andere-laender/haus-2/"]},
                        {"name": "PRICE", "values": ["50000"]},
                    ]
                },
            }
        ]
        scraper = hm.WillhabenScraper(session=None)
        assert scraper._parse_json_adverts(adverts) == []


class TestWillhabenHtmlFallbackParsing:
    HTML = """
    <div id="123456789">
      <a data-testid="search-result-entry-header-123456789" href="/iad/object/123456789">
        <h2>Haus in Wien <svg></svg></h2>
      </a>
    </div>
    <span data-testid="search-result-entry-price-123456789">65.000 €</span>
    """

    def test_extracts_id_title_url_price(self, hm):
        scraper = hm.WillhabenScraper(session=None)
        cards = scraper._parse_html_fallback_cards(self.HTML)
        assert len(cards) == 1
        listing_id, title, url, price, location = cards[0]
        assert listing_id == "wh_123456789"
        assert title == "Haus in Wien"
        assert url == "https://www.willhaben.at/iad/object/123456789"
        assert price == 65000.0
        assert location == ""


# ---------------------------------------------------------------------------
# Configuration / smoke tests
# ---------------------------------------------------------------------------


def test_price_range_is_sane(hm):
    assert 0 < hm.EUR_PRICE_FROM < hm.EUR_PRICE_TO


def test_blacklist_catches_both_spellings_of_presshaus(hm):
    # str.lower() keeps "ß", so "Preßhaus" needs its own entry next to "Presshaus".
    for title in ("Traditionelles Presshaus mit Keller", "Uriges Preßhaus in der Kellergasse"):
        assert any(word.lower() in title.lower() for word in hm.BLACKLIST), title


def test_blacklist_catches_forest_plots_but_not_houses_on_a_plot(hm):
    # House ads name their plot too, so plain "Grundstück" must not be blacklisted.
    def blacklisted(title):
        return any(word.lower() in title.lower() for word in hm.BLACKLIST)

    assert blacklisted("Waldgrundstück im Mühlviertel, ca. 5.000 m²")
    assert blacklisted("WALDGRUNDSTÜCKE in ruhiger Lage")
    assert not blacklisted("Kleines Haus mit großem Grundstück")
    assert not blacklisted("Mobilheim auf Pachtgrundstück am See")


def test_blacklist_catches_west_hungary(hm):
    # "in Ungarn" can't match these: "Westungarn" is one word.
    def blacklisted(title):
        return any(word.lower() in title.lower() for word in hm.BLACKLIST)

    assert blacklisted("Bauernhaus in Westungarn mit großem Garten")
    assert blacklisted("LANDHAUS IN WESTUNGARN – 2.000 m² Grundstück")
    assert not blacklisted("Kleines Haus im Westen von Wien")


def test_blacklist_catches_cellar_compartments_but_not_flats_with_one(hm):
    blacklisted = hm.HouseMonitor._title_blacklisted
    assert blacklisted("Kellerabteil in zentraler Lage!")
    assert blacklisted("2 Kellerabteile als Lagerfläche, U-Bahn nah")
    assert blacklisted("Lagerfläche: 2 KELLERABTEILE je ca. 5 m²")
    assert not blacklisted("2-Zimmer-Wohnung mit Balkon und Kellerabteil")
    assert not blacklisted("Kleine Wohnung mit Lift & Kellerabteil")
    # The plain BLACKLIST still applies through the same helper
    assert blacklisted("Uriges Preßhaus in der Kellergasse")
    assert not blacklisted("Kleines Haus mit Keller")


def test_site_blacklist_entries_are_postcode_street_title_words(hm):
    for postcode, street, title_words in hm.SITE_BLACKLIST:
        assert postcode.isdigit() and len(postcode) == 4
        assert street == street.strip()  # "" = the whole postcode
        # A tuple, not a bare string: ("mobilheim") would match single letters.
        assert isinstance(title_words, tuple)  # () = any title
        assert all(word and word == word.strip() for word in title_words)


class TestSiteBlacklist:
    @staticmethod
    def _at_site(hm, location, title="Haus"):
        listing = TestScrapeAndNotifyRetryCollection._listing(hm, "x_1", title, 30000.0)
        listing.location = location
        return _new_monitor(hm)._at_blacklisted_site(listing)

    def test_matches_every_sources_address_format(self, hm, monkeypatch):
        monkeypatch.setattr(hm, "SITE_BLACKLIST", [("9999", "Musterweg", ())])
        for location in (
            "9999 Musterstadt, 22. Bezirk, Musterweg",  # willhaben
            "9999 Musterstadt, Musterweg",  # Lystio, AlleImmobilien, Immodirekt
            "Musterweg, 9999 Musterstadt",  # ImmoScout24, Immobilien.net
            "9999 Musterstadt , MUSTERWEG 5",  # DerStandard
        ):
            assert self._at_site(hm, location), location

    def test_needs_both_the_postcode_and_the_street(self, hm, monkeypatch):
        monkeypatch.setattr(hm, "SITE_BLACKLIST", [("9999", "Musterweg", ())])
        assert not self._at_site(hm, "Musterweg, 8888 Nachbarort")  # same street, other town
        assert not self._at_site(hm, "9999 Musterstadt, Testgasse")  # same town, other street
        assert not self._at_site(hm, "Musterweg, 99990 Anderswo")  # postcode as a whole number
        assert not self._at_site(hm, "")  # sources that show no address

    def test_a_shortened_street_covers_every_spelling(self, hm, monkeypatch):
        monkeypatch.setattr(hm, "SITE_BLACKLIST", [("9999", "Musterstr", ())])
        for street in ("Musterstraße 10", "Musterstr. 10", "MUSTERSTRASSE 10"):
            assert self._at_site(hm, f"9999 Musterstadt, {street}"), street
        assert not self._at_site(hm, "9999 Musterstadt")  # an ad without a street

    def test_an_empty_street_covers_the_whole_postcode(self, hm, monkeypatch):
        monkeypatch.setattr(hm, "SITE_BLACKLIST", [("9999", "", ())])
        assert self._at_site(hm, "9999 Musterstadt")  # an ad without a street
        assert self._at_site(hm, "Testgasse 3, 9999 Musterstadt")
        assert not self._at_site(hm, "8888 Nachbarort")
        assert not self._at_site(hm, "99990 Anderswo")  # postcode as a whole number
        assert not self._at_site(hm, "")  # sources that show no address

    def test_title_words_keep_the_postcodes_other_ads(self, hm, monkeypatch):
        monkeypatch.setattr(hm, "SITE_BLACKLIST", [("9999", "", ("mobilheim", "campingplatz"))])
        place = "9999 Musterstadt"
        assert self._at_site(hm, place, "Gemütliches Mobilheim am See")
        assert self._at_site(hm, place, "Wohnmobilheim | sofort verfügbar")  # inside a word
        assert self._at_site(hm, place, "Ferienhaus am CAMPINGPLATZ")  # case-insensitive
        assert not self._at_site(hm, place, "Ferienhäuschen auf Pachtgrund")
        assert not self._at_site(hm, place, "Weinberg in Südostlage")
        assert not self._at_site(hm, "8888 Nachbarort", "Mobilheim am See")
        assert not self._at_site(hm, "", "Mobilheim am See")  # sources that show no address

    def test_site_ads_and_their_addressless_copies_stay_silent(self, hm, tmp_path, monkeypatch):
        monkeypatch.setattr(hm, "SITE_BLACKLIST", [("9999", "Musterweg", ())])
        make = TestScrapeAndNotifyRetryCollection._listing
        at_site = make(hm, "wh_1", "Ferienhaus am Teich", 30000.0, source="willhaben.at")
        at_site.location = "9999 Musterstadt, Musterweg"
        copy = make(hm, "fh_1", "Ferienhaus am Teich", 30000.0)  # this portal shows no address
        other = make(hm, "fh_2", "Haus am Waldrand", 30000.0)
        monitor = _new_monitor(hm)
        monitor.data_file = str(tmp_path / "seen.json")
        monitor.notifier = _StubNotifier()
        # The address-less copy comes first: the order of the sources must not matter.
        asyncio.run(monitor._scrape_and_notify([_OkScraper([copy, other]), _OkScraper([at_site])]))
        body = monitor.notifier.sent[0][1]
        assert "Haus am Waldrand" in body and "Ferienhaus am Teich" not in body
        assert set(monitor.seen) == {"wh_1", "fh_1", "fh_2"}
        # The address only feeds the check — the seen-DB format is unchanged.
        saved = json.loads((tmp_path / "seen.json").read_text(encoding="utf-8"))
        assert "location" not in saved["wh_1"]


def test_all_scrapers_are_constructible(hm):
    """Regression smoke test: every scraper class must be constructible with
    a session. If someone breaks an __init__, this catches it."""
    scraper_classes = [
        hm.ImmoScout24Scraper,
        hm.DibeoScraper,
        hm.FindMyHomeScraper,
        hm.WillhabenScraper,
        hm.FindheimScraper,
        hm.WohnnetScraper,
        hm.DerStandardScraper,
        hm.ImmodirektScraper,
        hm.RaiffeisenScraper,
        hm.OhneMaklerScraper,
        hm.ImmobIlienNetScraper,
        hm.ImmokralleScraper,
        hm.ImmiScraper,
        hm.BazarScraper,
        hm.ImmobilienDeScraper,
        hm.GoldgrubeScraper,
        hm.ImmoLive24Scraper,
        hm.DingDongScraper,
        hm.SonnbergerScraper,
        hm.HegerRealScraper,
        hm.HeuteScraper,
        hm.LystioScraper,
        hm.AlleImmobilienScraper,
    ]
    for cls in scraper_classes:
        assert cls(session=None) is not None


# ---------------------------------------------------------------------------
# fetch_text: retry on dropped keep-alive connections (the recurring
# "[Errno 32] Broken pipe" on Findheim/Raiffeisen/Willhaben page 2)
# ---------------------------------------------------------------------------


class _FakeResponse:
    # Deliberately a wrong charset label: fetch_bytes must hand it through
    # untouched so decode_utf8_or_latin1 can distrust it (the Goldgrube case).
    charset = "iso-8859-1"

    def __init__(self, status=200, body="ok"):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return self._body

    async def read(self):
        return self._body.encode("utf-8")

    async def json(self, content_type=None):
        return json.loads(self._body or "{}")


class _RaisingContext:
    """Mimics aiohttp's request context manager blowing up on __aenter__."""

    def __init__(self, exc):
        self._exc = exc

    async def __aenter__(self):
        raise self._exc

    async def __aexit__(self, *exc):
        return False


def _dns_timeout(host):
    """The error aiohttp raised on the Pi when a lookup timed out (its
    ClientConnectorDNSError subclass is missing from the pinned aiohttp)."""
    key = types.SimpleNamespace(host=host, port=443, ssl=True)
    return aiohttp.ClientConnectorError(key, OSError(None, "Timeout while contacting DNS servers"))


async def _no_sleep(*args, **kwargs):
    return None


class _FlakySession:
    """session.get()/post() fail with a connection error the first `failures`
    times; `error` builds the error (a broken pipe by default)."""

    def __init__(self, failures, status=200, body="ok", error=None):
        self.failures = failures
        self.status = status
        self.body = body
        self.error = error or (lambda: aiohttp.ClientOSError(32, "Broken pipe"))
        self.calls = 0
        self.methods = []
        self.kwargs = []

    def _answer(self, method, kwargs):
        self.calls += 1
        self.methods.append(method)
        self.kwargs.append(kwargs)
        if self.calls <= self.failures:
            return _RaisingContext(self.error())
        return _FakeResponse(status=self.status, body=self.body)

    def get(self, url, **kwargs):
        return self._answer("GET", kwargs)

    def post(self, url, **kwargs):
        return self._answer("POST", kwargs)


class TestFetchText:
    def test_retries_once_on_broken_pipe_then_succeeds(self):
        session = _FlakySession(failures=1)
        status, body = asyncio.run(fetch_text(session, "http://x", backoff=0))
        assert (status, body) == (200, "ok")
        assert session.calls == 2

    def test_gives_up_after_all_attempts_and_reraises(self):
        session = _FlakySession(failures=99)
        with pytest.raises(aiohttp.ClientConnectionError):
            asyncio.run(fetch_text(session, "http://x", attempts=3, backoff=0))
        assert session.calls == 3

    def test_non_200_is_returned_not_retried(self):
        # HTTP error statuses are the callers' business (their own
        # status-handling/break logic) - fetch_text must not retry them.
        session = _FlakySession(failures=0, status=404, body="not found")
        status, _ = asyncio.run(fetch_text(session, "http://x", backoff=0))
        assert status == 404
        assert session.calls == 1

    def test_fetch_bytes_retries_and_returns_raw_body_and_charset(self):
        # The Goldgrube path: raw bytes + the (possibly wrong) declared
        # charset come back untouched, so decode_utf8_or_latin1 stays in
        # charge of decoding — with the same retry as fetch_text.
        session = _FlakySession(failures=1, body="Grünen")
        status, raw, charset = asyncio.run(fetch_bytes(session, "http://x", backoff=0))
        assert status == 200
        assert raw == "Grünen".encode("utf-8")
        assert charset == "iso-8859-1"
        assert session.calls == 2

    def test_retries_a_dns_timeout(self):
        session = _FlakySession(failures=1, error=lambda: _dns_timeout("example.at"))
        status, body = asyncio.run(fetch_text(session, "http://x", backoff=0))
        assert (status, body) == (200, "ok")
        assert session.calls == 2

    def test_post_text_retries_with_the_same_form(self):
        session = _FlakySession(failures=2, error=lambda: _dns_timeout("example.at"))
        status, body = asyncio.run(post_text(session, "http://x", data="a=1", backoff=0))
        assert (status, body) == (200, "ok")
        assert session.methods == ["POST", "POST", "POST"]
        assert [kwargs["data"] for kwargs in session.kwargs] == ["a=1"] * 3

    def test_post_text_gives_up_after_all_attempts_and_reraises(self):
        session = _FlakySession(failures=99)
        with pytest.raises(aiohttp.ClientConnectionError):
            asyncio.run(post_text(session, "http://x", attempts=3, backoff=0))
        assert session.calls == 3


# ---------------------------------------------------------------------------
# _scrape_and_notify: collecting failed sources for the same-day retry pass
# ---------------------------------------------------------------------------


class _StubNotifier:
    def __init__(self):
        self.sent = []

    async def send(self, subject, body):
        self.sent.append((subject, body))
        return True


class _OkScraper:
    incomplete = False

    def __init__(self, listings):
        self._listings = listings

    async def fetch_listings(self):
        return self._listings


class _IncompleteScraper(_OkScraper):
    """Returned partial results, but flagged itself incomplete (page error)."""

    incomplete = True


class _CrashingScraper:
    async def fetch_listings(self):
        raise RuntimeError("boom")


class TestScrapeAndNotifyRetryCollection:
    @staticmethod
    def _listing(hm, id_, title, price, source="findheim.at"):
        return hm.Listing(
            id=id_,
            title=title,
            price=price,
            url=f"http://example.test/{id_}",
            source=source,
            first_seen="2026-07-13T16:00:00",
            last_seen="2026-07-13T16:00:00",
        )

    def test_failed_sources_returned_and_partial_results_still_notified(self, hm, tmp_path):
        monitor = _new_monitor(hm)
        monitor.notifier = _StubNotifier()

        ok = _OkScraper([self._listing(hm, "fh_ok1", "Haus in Graz", 30000.0)])
        partial = _IncompleteScraper(
            [self._listing(hm, "wh_p1", "Keller in Wien", 15000.0, source="willhaben.at")]
        )
        crashed = _CrashingScraper()

        monitor.data_file = str(tmp_path / "seen.json")
        failed = asyncio.run(monitor._scrape_and_notify([ok, partial, crashed]))

        # The crashed AND the partial scraper are queued for retry; the healthy
        # one is not.
        assert failed == [partial, crashed]
        # The incomplete scraper's partial results are NOT thrown away: they go
        # out in the main email immediately.
        assert len(monitor.notifier.sent) == 1
        body = monitor.notifier.sent[0][1]
        assert "Haus in Graz" in body
        assert "Keller in Wien" in body

    def test_healthy_run_returns_no_failures_and_sends_nothing(self, hm, tmp_path):
        monitor = _new_monitor(hm)
        monitor.notifier = _StubNotifier()

        monitor.data_file = str(tmp_path / "seen.json")
        failed = asyncio.run(monitor._scrape_and_notify([_OkScraper([])]))

        assert failed == []
        assert monitor.notifier.sent == []


# ---------------------------------------------------------------------------
# Every scraper flags itself incomplete on a fetch error, so the same-day
# retry pass covers all sources — not just the few that used to hit broken
# pipes (sources that timed out at the daily run were otherwise skipped until the
# next day's run).
# ---------------------------------------------------------------------------


class _TimeoutSession:
    """Every request times out — the daily run's concurrent-peak failure mode."""

    def get(self, url, **kwargs):
        return _RaisingContext(asyncio.TimeoutError())

    post = get


class _EmptyPageSession:
    """Every request succeeds with an empty page: a clean run with 0 results."""

    def get(self, url, **kwargs):
        return _FakeResponse(body="")

    post = get


class _FakeUrlopenResponse:
    """Immokralle fetches through urllib, not the aiohttp session."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return b""


def _urlopen_timeout(*args, **kwargs):
    raise TimeoutError("timed out")


@pytest.mark.parametrize("name", _scrapers_module.__all__)
class TestEveryScraperFlagsIncomplete:
    def test_fetch_error_sets_incomplete(self, hm, name, monkeypatch):
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_timeout)
        scraper = getattr(hm, name)(session=_TimeoutSession())
        asyncio.run(scraper.fetch_listings())
        assert scraper.incomplete is True

    def test_flag_resets_on_a_clean_run(self, hm, name, monkeypatch):
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeUrlopenResponse())
        scraper = getattr(hm, name)(session=_EmptyPageSession())
        scraper.incomplete = True  # left over from an earlier failed run
        assert asyncio.run(scraper.fetch_listings()) == []
        assert scraper.incomplete is False


class _StatusSession:
    """Every request is answered with the given (non-200) HTTP status."""

    def __init__(self, status):
        self.status = status

    def get(self, url, **kwargs):
        return _FakeResponse(status=self.status, body="")

    post = get


def _urlopen_http_503(url, *args, **kwargs):
    raise urllib.error.HTTPError(getattr(url, "full_url", url), 503, "unavailable", None, None)


@pytest.mark.parametrize("name", _scrapers_module.__all__)
class TestEveryScraperProbe:
    """probe() feeds the health check: it must parse with the scraper's own
    code and let every failure through (an error must never look like an
    empty page)."""

    def test_empty_page_parses_to_no_cards(self, hm, name, monkeypatch):
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _FakeUrlopenResponse())
        scraper = getattr(hm, name)(session=_EmptyPageSession())
        assert asyncio.run(scraper.probe()) == []

    def test_timeout_propagates(self, hm, name, monkeypatch):
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_timeout)
        scraper = getattr(hm, name)(session=_TimeoutSession())
        with pytest.raises(TimeoutError):
            asyncio.run(scraper.probe())

    def test_non_200_propagates(self, hm, name, monkeypatch):
        monkeypatch.setattr(urllib.request, "urlopen", _urlopen_http_503)
        scraper = getattr(hm, name)(session=_StatusSession(503))
        with pytest.raises((HTTPStatusError, urllib.error.HTTPError)):
            asyncio.run(scraper.probe())


# ---------------------------------------------------------------------------
# Daily source health check (house_monitor/health.py)
# ---------------------------------------------------------------------------


class _ProbeScraper:
    """A stand-in source: probe() returns `cards`, or raises `error` for the
    first `failures` calls."""

    def __init__(self, cards=(), error=None, failures=0):
        self.cards = list(cards)
        self.error = error
        self.failures = failures
        self.probes = 0

    async def probe(self):
        self.probes += 1
        if self.error is not None and self.probes <= self.failures:
            raise self.error
        return self.cards


_PRICED = [("x_1", "Haus", "http://example.test/1", 250000.0)]
_UNPRICED = [("x_1", "Haus", "http://example.test/1", 0.0)]


@pytest.fixture
def no_probe_delay(monkeypatch):
    monkeypatch.setattr(_health, "HEALTH_PROBE_RETRY_DELAY", 0)


class TestHealthDiagnose:
    def test_source_with_results_is_healthy_without_probing(self):
        scraper = _ProbeScraper()
        assert asyncio.run(_health.diagnose(scraper, 5, fetch_failed=False)) is None
        assert scraper.probes == 0

    def test_failed_fetch_with_zero_results_is_broken_without_probing(self):
        scraper = _ProbeScraper(cards=_PRICED)
        reason = asyncio.run(_health.diagnose(scraper, 0, fetch_failed=True))
        assert "hibával" in reason
        assert scraper.probes == 0

    def test_nothing_in_price_range_but_site_works_is_healthy(self):
        # The OhneMakler/Immobilien.de case: 0 in 3000-70000, but the
        # unfiltered page has priced listings.
        assert asyncio.run(_health.diagnose(_ProbeScraper(cards=_PRICED), 0, False)) is None

    def test_no_cards_on_the_unfiltered_page_is_broken(self):
        reason = asyncio.run(_health.diagnose(_ProbeScraper(cards=[]), 0, False))
        assert "sem talált" in reason

    def test_cards_without_any_price_is_broken(self):
        # The ImmoScout24 case: cards are found, but no price can be read.
        reason = asyncio.run(_health.diagnose(_ProbeScraper(cards=_UNPRICED * 3), 0, False))
        assert "3 hirdetés" in reason and "árat" in reason

    def test_probe_error_is_retried_then_reported_with_its_type(self, no_probe_delay):
        scraper = _ProbeScraper(error=asyncio.TimeoutError(), failures=99)
        reason = asyncio.run(_health.diagnose(scraper, 0, False))
        assert scraper.probes == _health.HEALTH_PROBE_ATTEMPTS
        # str(TimeoutError()) is '' - the type name must still show up.
        assert "TimeoutError" in reason

    def test_one_off_probe_error_recovers_on_retry(self, no_probe_delay):
        scraper = _ProbeScraper(cards=_PRICED, error=ConnectionResetError(), failures=1)
        assert asyncio.run(_health.diagnose(scraper, 0, False)) is None
        assert scraper.probes == 2


def test_format_error_keeps_the_type_of_an_empty_message():
    assert _health.format_error(asyncio.TimeoutError()) == "TimeoutError"
    assert _health.format_error(ValueError("bad")) == "ValueError: bad"


class TestStreaksAndAlertText:
    def test_update_streaks_counts_consecutive_days(self):
        previous = {
            "source:A": {"days": 1, "last": "2026-10-09", "reason": "old"},
            "source:B": {"days": 3, "last": "2026-10-09", "reason": "gone today"},
            "source:C": {"days": 5, "last": "2026-10-07", "reason": "a day was skipped"},
        }
        findings = {"source:A": "r", "source:C": "again", "internal:db_save": "x"}
        streaks = _health.update_streaks(previous, findings, "2026-10-10")
        assert {key: s["days"] for key, s in streaks.items()} == {
            "source:A": 2,  # yesterday too -> continues
            "source:C": 1,  # not yesterday -> starts over
            "internal:db_save": 1,
        }  # B wasn't found today -> dropped
        assert streaks["source:A"] == {"days": 2, "last": "2026-10-10", "reason": "r"}

    def test_due_alerts_need_two_days_and_get_readable_labels(self):
        streaks = {
            "source:ImmoScout24": {"days": 2, "last": "d", "reason": "r1"},
            "source:Dibeo": {"days": 1, "last": "d", "reason": "r2"},
            "internal:email_send": {"days": 3, "last": "d", "reason": "r3"},
        }
        assert _health.due_alerts(streaks) == [
            {"label": "Email-küldés", "days": 3, "reason": "r3"},
            {"label": "ImmoScout24", "days": 2, "reason": "r1"},
        ]

    def test_missed_days(self):
        assert _health.missed_days("2026-10-07", "2026-10-10") == ["2026-10-08", "2026-10-09"]
        assert _health.missed_days("2026-10-09", "2026-10-10") == []
        assert _health.missed_days(None, "2026-10-10") == []

    def test_subject_names_the_errors(self):
        assert _health.email_subject(5, 0) == "Ingatlanok: 5 db"
        assert _health.email_subject(5, 2) == "Ingatlanok: 5 db + 2 hiba"
        assert _health.email_subject(0, 1) == "Ingatlanok: 1 hiba"

    def test_alert_section(self):
        assert _health.build_alert_section([]) == ""
        text = _health.build_alert_section(
            [
                {"label": "ImmoScout24", "days": 2, "reason": "nincs ár"},
                {"label": "Kimaradt futás", "days": None, "reason": "nem futott"},
            ]
        )
        assert "HIBÁK" in text
        assert "- ImmoScout24 (2. napja): nincs ár\n" in text
        assert "- Kimaradt futás: nem futott\n" in text


def _yesterday():
    return (datetime.now().date() - timedelta(days=1)).isoformat()


def _today():
    return datetime.now().date().isoformat()


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    """The health state file of the monitors _new_monitor() makes in this test."""
    path = tmp_path / "health.json"
    monkeypatch.setitem(_MONITOR_STATE, "health_state_file", str(path))
    monkeypatch.setitem(_MONITOR_STATE, "data_file", str(tmp_path / "seen.json"))
    return path


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class _ResultNotifier(_StubNotifier):
    def __init__(self, result=True):
        super().__init__()
        self.result = result

    async def send(self, subject, body):
        self.sent.append((subject, body))
        return self.result


class TestEndOfDayCheck:
    def test_a_source_broken_on_two_days_becomes_a_pending_alert(self, hm, state_file):
        monitor = _new_monitor(hm)
        broken = _ProbeScraper(cards=[])  # 0 today, and the unfiltered page is empty
        monitor.day_counts = {"_ProbeScraper": 0}

        asyncio.run(monitor._end_of_day_check([broken], []))  # day 1
        assert _read(state_file)["pending_alerts"] == []

        state = _read(state_file)
        state["last_check_date"] = _yesterday()
        state["streaks"]["source:_ProbeScraper"]["last"] = _yesterday()
        state_file.write_text(json.dumps(state), encoding="utf-8")
        asyncio.run(monitor._end_of_day_check([broken], []))  # day 2
        alerts = _read(state_file)["pending_alerts"]
        assert [(a["label"], a["days"]) for a in alerts] == [("_ProbeScraper", 2)]

    def test_a_second_check_on_the_same_day_counts_nothing(self, hm, state_file):
        monitor = _new_monitor(hm)
        monitor.day_counts = {"_ProbeScraper": 0}
        asyncio.run(monitor._end_of_day_check([_ProbeScraper(cards=[])], []))
        asyncio.run(monitor._end_of_day_check([_ProbeScraper(cards=[])], []))
        assert _read(state_file)["streaks"]["source:_ProbeScraper"]["days"] == 1

    def test_own_errors_of_two_days_become_a_pending_alert(self, hm, state_file):
        state_file.write_text(
            json.dumps(
                {
                    "last_check_date": _yesterday(),
                    "streaks": {
                        "internal:email_send": {"days": 1, "last": _yesterday(), "reason": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )
        monitor = _new_monitor(hm)
        monitor.today_errors = {"email_send": "nem sikerült elküldeni"}
        asyncio.run(monitor._end_of_day_check([], [], check_sources=False))
        assert _read(state_file)["pending_alerts"] == [
            {"label": "Email-küldés", "days": 2, "reason": "nem sikerült elküldeni"}
        ]
        assert monitor.today_errors == {}  # counted, so cleared

    def test_a_crash_inside_the_check_never_propagates(self, hm, tmp_path, monkeypatch):
        # An unwritable state path makes save_state raise.
        monitor = _new_monitor(hm)
        monitor.health_state_file = str(tmp_path / "missing-dir" / "h.json")
        asyncio.run(monitor._end_of_day_check([_ProbeScraper(cards=[])], []))  # must not raise
        assert "health_check" in monitor.today_errors


class TestErrorsInTheDailyEmail:
    ALERT = {"label": "ImmoScout24", "days": 2, "reason": "nincs ár"}

    def test_errors_alone_still_send_an_email_flagged_hiba(self, hm, state_file):
        monitor = _new_monitor(hm)
        monitor.notifier = _ResultNotifier()
        asyncio.run(monitor._scrape_and_notify([_OkScraper([])], alerts=[self.ALERT]))
        subject, body = monitor.notifier.sent[0]
        assert subject == "Ingatlanok: 1 hiba"
        assert "ImmoScout24 (2. napja): nincs ár" in body

    def test_listings_and_errors_share_one_email(self, hm, state_file):
        monitor = _new_monitor(hm)
        monitor.notifier = _ResultNotifier()
        listing = TestScrapeAndNotifyRetryCollection._listing(hm, "fh_1", "Haus", 30000.0)
        asyncio.run(monitor._scrape_and_notify([_OkScraper([listing])], alerts=[self.ALERT]))
        subject, body = monitor.notifier.sent[0]
        assert subject == "Ingatlanok: 1 db + 1 hiba"
        assert body.index("Haus") < body.index("HIBÁK")

    def test_a_failed_send_is_an_error_of_the_day(self, hm, state_file):
        monitor = _new_monitor(hm)
        monitor.notifier = _ResultNotifier(result=False)
        listing = TestScrapeAndNotifyRetryCollection._listing(hm, "fh_1", "Haus", 30000.0)
        asyncio.run(monitor._scrape_and_notify([_OkScraper([listing])]))
        assert monitor.last_email_ok is False
        assert "email_send" in monitor.today_errors
        assert "fh_1" not in monitor.seen  # not persisted: re-sent on the next run

    def test_daily_run_reports_pending_alerts_once_sent(self, hm, state_file):
        state_file.write_text(json.dumps({"pending_alerts": [self.ALERT]}), encoding="utf-8")
        monitor = _new_monitor(hm)
        monitor.notifier = _ResultNotifier()
        asyncio.run(monitor._daily_run([_OkScraper([])]))
        assert monitor.notifier.sent[0][0] == "Ingatlanok: 1 hiba"
        state = _read(state_file)
        assert state["pending_alerts"] == []
        assert state["last_run_date"] == _today()

    def test_pending_alerts_survive_a_failed_send(self, hm, state_file):
        state_file.write_text(json.dumps({"pending_alerts": [self.ALERT]}), encoding="utf-8")
        monitor = _new_monitor(hm)
        monitor.notifier = _ResultNotifier(result=False)
        asyncio.run(monitor._daily_run([_OkScraper([])]))
        assert _read(state_file)["pending_alerts"] == [self.ALERT]

    def test_two_or_more_missed_days_are_reported(self, hm, state_file):
        three_days_ago = (datetime.now().date() - timedelta(days=3)).isoformat()
        state_file.write_text(json.dumps({"last_run_date": three_days_ago}), encoding="utf-8")
        monitor = _new_monitor(hm)
        alerts = monitor._start_of_day()
        assert [a["label"] for a in alerts] == ["Kimaradt futás"]
        assert "2 napig nem futott" in alerts[0]["reason"]

    def test_a_single_missed_day_is_not_reported(self, hm, state_file):
        two_days_ago = (datetime.now().date() - timedelta(days=2)).isoformat()
        state_file.write_text(json.dumps({"last_run_date": two_days_ago}), encoding="utf-8")
        assert _new_monitor(hm)._start_of_day() == []


class TestPartialLossRules:
    def test_drop_needs_history_and_a_real_baseline(self):
        assert _health.drop_reason([20] * 6, 0) is None  # too little history
        assert _health.drop_reason([3] * 10, 0) is None  # median below 5
        assert _health.drop_reason([20] * 10, 9) is None  # 9 >= 0.4 * 20
        assert "ma csak 7 találat" in _health.drop_reason([20] * 10, 7)

    def test_history_keeps_a_window(self):
        assert _health.push_history(list(range(14)), 99) == list(range(1, 14)) + [99]

    def test_coverage(self):
        assert _health.coverage_reason(54, 54) is None
        assert _health.coverage_reason(44, 54) is None  # 81%: within tolerance
        assert "54 találat" in _health.coverage_reason(29, 54)
        assert _health.coverage_reason(0, 0) is None


class _NamedScraper(_OkScraper):
    """A source with a fixed day count and optional coverage."""

    def __init__(self, coverage=None):
        super().__init__([])
        self.coverage = coverage

    async def probe(self):
        return _PRICED


class TestPartialLossFindings:
    def test_drop_coverage_and_late(self, hm):
        monitor = _new_monitor(hm)
        dropping, short, late = _NamedScraper(), _NamedScraper(coverage=(29, 54)), object()
        monitor.day_counts = {"_NamedScraper": 3}
        monitor.day_late = [late]
        state = {"count_history": {"_NamedScraper": [20] * 10}}
        findings = {}
        monitor._source_findings_without_probe([dropping, short], state, findings)
        assert "ma csak 3 találat" in findings["drop:_NamedScraper"]
        assert "54 találat" in findings["coverage:_NamedScraper"]
        assert "újrapróbálásból" in findings["late:object"]
        assert state["count_history"]["_NamedScraper"][-1] == 3

    def test_a_broken_source_is_not_also_dropping(self, hm, state_file):
        state_file.write_text(
            json.dumps({"count_history": {"_ProbeScraper": [20] * 10}}), encoding="utf-8"
        )
        monitor = _new_monitor(hm)
        monitor.day_counts = {"_ProbeScraper": 0}
        asyncio.run(monitor._end_of_day_check([_ProbeScraper(cards=[])], []))
        assert set(_read(state_file)["streaks"]) == {"source:_ProbeScraper"}


class _FlakyOnceScraper(_OkScraper):
    """Fails at the daily run, succeeds on the retry."""

    def __init__(self):
        super().__init__([])
        self.calls = 0

    async def fetch_listings(self):
        self.calls += 1
        self.incomplete = self.calls == 1
        return []


class TestSecondsUntilDailyRun:
    @staticmethod
    def _wait_at(hm, monkeypatch, now):
        class _FixedNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        monkeypatch.setattr(hm, "datetime", _FixedNow)
        return _new_monitor(hm)._seconds_until_daily_run()

    def test_the_run_starts_at_15_00(self, hm):
        assert hm.DAILY_RUN_HOUR == 15

    def test_before_the_run_hour_it_waits_for_today(self, hm, monkeypatch):
        wait = self._wait_at(hm, monkeypatch, datetime(2026, 10, 26, 14, 30))
        assert wait == 30 * 60

    def test_from_the_run_hour_on_it_waits_for_tomorrow(self, hm, monkeypatch):
        assert self._wait_at(hm, monkeypatch, datetime(2026, 10, 26, 15, 0)) == 24 * 3600
        wait = self._wait_at(hm, monkeypatch, datetime(2026, 10, 26, 16, 20))
        assert wait == (22 * 60 + 40) * 60

    @pytest.fixture
    def vienna_time(self):
        old = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Vienna"
        time.tzset()
        yield
        if old is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = old
        time.tzset()

    def test_a_wait_across_the_autumn_dst_switch_is_an_hour_longer(
        self, hm, monkeypatch, vienna_time
    ):
        # 18:00 CEST -> 15:00 CET the next day: 22 real hours, not 21
        wait = self._wait_at(hm, monkeypatch, datetime(2026, 10, 24, 18, 0))
        assert wait == 22 * 3600

    def test_a_wait_across_the_spring_dst_switch_is_an_hour_shorter(
        self, hm, monkeypatch, vienna_time
    ):
        # 18:00 CET -> 15:00 CEST the next day: 20 real hours, not 21
        wait = self._wait_at(hm, monkeypatch, datetime(2027, 3, 27, 18, 0))
        assert wait == 20 * 3600


def test_memory_snapshot_never_raises(hm):
    snapshot = hm.HouseMonitor._memory_snapshot()
    assert snapshot.startswith("VmRSS=") or snapshot.startswith("unavailable")


def test_session_connects_over_ipv4_only(hm):
    # The Pi has no IPv6 route: an IPv6-only DNS answer must never be used
    async def make():
        session = hm.HouseMonitor._new_session()
        try:
            return session.connector.family
        finally:
            await session.close()

    assert asyncio.run(make()) == socket.AF_INET


class TestLateSources:
    def test_a_source_rescued_by_the_retry_is_late(self, hm, state_file, monkeypatch):
        monkeypatch.setattr(hm, "INCOMPLETE_RETRY_DELAYS", (0,))
        monitor = _new_monitor(hm)
        monitor.notifier = _ResultNotifier()
        flaky, fine = _FlakyOnceScraper(), _OkScraper([])
        assert asyncio.run(monitor._daily_run([flaky, fine])) == []
        assert monitor.day_late == [flaky]


class TestScrapeAndNotifyDbUpdate:
    _listing = staticmethod(TestScrapeAndNotifyRetryCollection._listing)

    def test_hidden_price_drop_keeps_original_first_seen(self, hm, tmp_path):
        # A price drop hidden as a cross-platform duplicate used to be stored
        # with the scraper's fresh first_seen, erasing when we first saw it.
        monitor = _new_monitor(hm)
        monitor.notifier = _StubNotifier()
        recent = datetime.now().isoformat()
        original = self._listing(hm, "heger_1", "Mobilheim mit Garten am Badesee", 25000.0)
        original.first_seen = "2026-07-23T16:00:00"
        original.last_seen = recent
        twin = self._listing(
            hm, "wh_1", "Mobilheim mit Garten am Badesee", 18000.0, source="willhaben.at"
        )
        twin.last_seen = recent
        monitor.seen = {"heger_1": original, "wh_1": twin}
        dropped = self._listing(hm, "heger_1", "Mobilheim mit Garten am Badesee", 18000.0)
        dropped.first_seen = recent

        monitor.data_file = str(tmp_path / "seen.json")
        asyncio.run(monitor._scrape_and_notify([_OkScraper([dropped])]))

        assert monitor.notifier.sent == []  # hidden as a duplicate of wh_1
        assert monitor.seen["heger_1"].price == 18000.0
        assert monitor.seen["heger_1"].first_seen == "2026-07-23T16:00:00"


# ---------------------------------------------------------------------------
# Startup checks (house_monitor/startup.py, main --check): the state
# directory, the lock, the mail credential
# ---------------------------------------------------------------------------

PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)

_CREDENTIAL = (
    "SMTP_SERVER=smtp.example.test\n"
    "SMTP_PORT=587\n"
    "SENDER_EMAIL=sender@example.test\n"
    "SENDER_PASSWORD=Very-Secret-Pw\n"
    "RECIPIENT_EMAIL=recipient@example.test\n"
)


@pytest.fixture
def service_env(tmp_path, monkeypatch):
    """The environment systemd gives the service: INVOCATION_ID, an empty
    state directory and a complete mail credential — and no SMTP_*
    variables (the developer's shell may have some)."""
    state = tmp_path / "state"
    state.mkdir()
    creds = tmp_path / "credentials"
    creds.mkdir()
    (creds / "smtp").write_text(_CREDENTIAL, encoding="utf-8")
    monkeypatch.setenv("INVOCATION_ID", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("STATE_DIRECTORY", str(state))
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    for key in _startup.SMTP_KEYS:
        monkeypatch.delenv(key, raising=False)
    # main() installs a SIGTERM handler; keep the test process's own.
    monkeypatch.setattr(_main.signal, "signal", lambda *args: None)
    return types.SimpleNamespace(state=state, creds=creds, credential=creds / "smtp")


@pytest.fixture
def stub_monitor(monkeypatch):
    """Replaces HouseMonitor in main(): records what it was given and
    whether the lock was held while it "ran". Returns the instances made."""
    made = []

    class _StubMonitor:
        def __init__(self, state, email_config):
            self.state = state
            self.email_config = email_config
            self.lock_held = None
            made.append(self)

        async def run(self, run_now=False):
            self.run_now = run_now
            with open(self.state.lock_file, "a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.lock_held = False
                except BlockingIOError:
                    self.lock_held = True

    monkeypatch.setattr(_main, "HouseMonitor", _StubMonitor)
    return made


def _hold_lock(path):
    """Another monitor's lock on `path` (flock: per open file, so this
    process conflicts with itself too). Close the result to release it."""
    holder = open(path, "a")
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return holder


class TestStateDirectory:
    def test_the_service_uses_state_directory(self, service_env):
        assert _startup.resolve_state_dir(os.environ) == str(service_env.state)

    def test_the_write_check_leaves_nothing_behind(self, service_env):
        _startup.resolve_state_dir(os.environ)
        assert os.listdir(service_env.state) == []

    @pytest.mark.parametrize(
        "value, problem",
        [
            (None, "is not set"),
            ("", "is not set"),
            ("state", "not an absolute path"),  # exists relative to the cwd
            ("{state}:{other}", "several directories"),  # systemd's join of two
            ("{missing}", "not an existing directory"),
            ("{file}", "not an existing directory"),
        ],
        ids=["unset", "empty", "relative", "two-directories", "nonexistent", "a-file"],
    )
    def test_no_usable_state_directory_is_a_config_error(
        self, service_env, stub_monitor, tmp_path, monkeypatch, capsys, value, problem
    ):
        other = tmp_path / "other"
        other.mkdir()
        (tmp_path / "a-file").write_text("", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        if value is None:
            monkeypatch.delenv("STATE_DIRECTORY")
        else:
            monkeypatch.setenv(
                "STATE_DIRECTORY",
                value.format(
                    state=service_env.state,
                    other=other,
                    missing=tmp_path / "missing",
                    file=tmp_path / "a-file",
                ),
            )
        with pytest.raises(_startup.ConfigError, match=f"STATE_DIRECTORY.*{problem}"):
            _startup.resolve_state_dir(os.environ)
        # No fallback anywhere: main() stops with EX_CONFIG.
        assert _main.main([]) == 78
        assert stub_monitor == []
        assert "STATE_DIRECTORY" in capsys.readouterr().err

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can write a read-only directory")
    def test_a_read_only_state_directory_is_a_config_error(self, service_env, stub_monitor):
        service_env.state.chmod(0o500)
        try:
            with pytest.raises(_startup.ConfigError, match="not writable"):
                _startup.resolve_state_dir(os.environ)
            assert _main.main([]) == 78
            assert stub_monitor == []
        finally:
            service_env.state.chmod(0o700)

    def test_importing_the_package_runs_no_gate(self, monkeypatch):
        # The tests and scripts/live_smoke_check.py import it in any environment.
        monkeypatch.setenv("INVOCATION_ID", "0123456789abcdef0123456789abcdef")
        for name in ("STATE_DIRECTORY", "CREDENTIALS_DIRECTORY"):
            monkeypatch.delenv(name, raising=False)
        imported = subprocess.run(
            [sys.executable, "-B", "-c", "import house_monitor.main, scripts.live_smoke_check"],
            cwd=PROJECT_ROOT,
            env=dict(os.environ),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert imported.returncode == 0, imported.stderr

    def test_a_manual_run_keeps_its_state_in_the_project_root(self, monkeypatch):
        monkeypatch.delenv("INVOCATION_ID", raising=False)
        monkeypatch.setenv("STATE_DIRECTORY", "/somewhere/else")  # only the service reads it
        assert _startup.resolve_state_dir(os.environ) == PROJECT_ROOT


class TestStatePaths:
    def test_every_state_file_is_in_the_state_directory(self, tmp_path):
        paths = _startup.StatePaths.in_dir(str(tmp_path))
        assert paths.data_file == str(tmp_path / "seen-houses.json")
        assert paths.health_state_file == str(tmp_path / "health-check-state.json")
        assert paths.lock_file == str(tmp_path / "house-monitor.lock")

    def test_the_startup_checks_put_state_and_lock_in_the_state_directory(self, service_env):
        startup = _startup.run_startup_checks(os.environ)
        startup.lock.close()
        state = str(service_env.state)
        assert startup.state == _startup.StatePaths.in_dir(state)
        assert startup.lock.name == os.path.join(state, "house-monitor.lock")

    def test_the_monitor_writes_its_state_only_into_the_state_directory(
        self, hm, service_env, monkeypatch
    ):
        monkeypatch.setattr(hm.HouseMonitor, "_setup_logging", lambda self: None)
        state = _startup.StatePaths.in_dir(str(service_env.state))
        monitor = hm.HouseMonitor(state, {"smtp_server": "x"})
        monitor.seen = {
            "x_1": hm.Listing(
                id="x_1",
                title="T",
                price=1.0,
                url="http://x",
                source="s",
                first_seen="t",
                last_seen="t",
            )
        }
        asyncio.run(monitor._save_db())
        monitor._start_of_day()
        assert sorted(os.listdir(service_env.state)) == [
            "health-check-state.json",
            "seen-houses.json",
        ]
        assert monitor.notifier.config == {"smtp_server": "x"}

    def test_main_holds_the_state_directory_lock_while_the_monitor_runs(
        self, service_env, stub_monitor
    ):
        assert _main.main([]) == 0
        (monitor,) = stub_monitor
        assert monitor.state == _startup.StatePaths.in_dir(str(service_env.state))
        assert monitor.lock_held is True
        assert monitor.email_config["sender_password"] == "Very-Secret-Pw"
        # ... and lets it go once the monitor stops.
        _hold_lock(service_env.state / "house-monitor.lock").close()


class TestLock:
    def test_a_held_lock_means_another_monitor_is_running(self, service_env, stub_monitor, capsys):
        holder = _hold_lock(service_env.state / "house-monitor.lock")
        try:
            assert _main.main([]) == 1
        finally:
            holder.close()
        assert stub_monitor == []
        out = capsys.readouterr().out
        assert "already running" in out
        assert str(service_env.state / "house-monitor.lock") in out

    def test_a_lock_file_that_cannot_be_opened_is_a_config_error(
        self, service_env, stub_monitor, capsys
    ):
        (service_env.state / "house-monitor.lock").mkdir()  # open() fails
        assert _main.main([]) == 78
        assert stub_monitor == []
        captured = capsys.readouterr()
        assert "already running" not in captured.out + captured.err
        assert "lock file" in captured.err

    def test_a_failing_flock_is_a_config_error(self, service_env, stub_monitor, monkeypatch):
        def _no_locks(*args):
            raise OSError(errno.ENOLCK, "No locks available")

        monkeypatch.setattr(_startup.fcntl, "flock", _no_locks)
        assert _main.main([]) == 78
        assert stub_monitor == []


class TestMailCredential:
    def test_values_are_taken_literally(self):
        settings = _startup.parse_credential(
            "SENDER_PASSWORD= pa=ss#wo \"rd\" 'x' $HOME \\t \n"
            'SENDER_EMAIL="quoted@example.test"\n'
        )
        assert settings == {
            "SENDER_PASSWORD": " pa=ss#wo \"rd\" 'x' $HOME \\t ",
            "SENDER_EMAIL": '"quoted@example.test"',
        }

    def test_crlf_line_ends_are_cut(self):
        settings = _startup.parse_credential("SMTP_SERVER=smtp.example.test\r\nSMTP_PORT=465\r\n")
        assert settings == {"SMTP_SERVER": "smtp.example.test", "SMTP_PORT": "465"}

    def test_comment_and_empty_lines_are_skipped(self):
        settings = _startup.parse_credential(
            "# SMTP_SERVER=commented.example.test\n"
            "\n"
            "\r\n"
            "#SENDER_EMAIL=commented@example.test\n"
            "SMTP_SERVER=smtp.example.test\n"
        )
        assert settings == {"SMTP_SERVER": "smtp.example.test"}

    def test_only_the_exact_keys_are_read(self):
        settings = _startup.parse_credential(
            "XSMTP_SERVER=prefixed\n"
            "SMTP_SERVERX=suffixed\n"
            "SMTP_SERVER_=suffixed\n"
            "export SMTP_SERVER=exported\n"
            " SMTP_SERVER=indented\n"
            "smtp_server=lowercase\n"
            "SMTP_SERVER\n"  # no "="
            "OTHER_SECRET=unknown\n"
        )
        assert settings == {}

    def test_a_value_is_split_only_at_newlines(self):
        # str.splitlines() would also split at these.
        settings = _startup.parse_credential("SENDER_PASSWORD=a\x0bb\x0cc\x1cd\x85e\u2028f\n")
        assert settings == {"SENDER_PASSWORD": "a\x0bb\x0cc\x1cd\x85e\u2028f"}

    def test_a_later_line_wins(self):
        settings = _startup.parse_credential("SMTP_PORT=25\nSMTP_PORT=587\n")
        assert settings == {"SMTP_PORT": "587"}

    def test_the_service_reads_the_credential_not_the_environment(self, service_env, monkeypatch):
        monkeypatch.setenv("SMTP_SERVER", "env.example.test")
        monkeypatch.setenv("SENDER_PASSWORD", "env-password")
        config, source = _startup.load_email_config(os.environ)
        assert config == {
            "smtp_server": "smtp.example.test",
            "smtp_port": 587,
            "sender_email": "sender@example.test",
            "sender_password": "Very-Secret-Pw",
            "recipient_email": "recipient@example.test",
        }
        assert str(service_env.credential) in source

    def test_the_service_has_no_fallback_to_the_environment(
        self, service_env, stub_monitor, monkeypatch
    ):
        service_env.credential.unlink()
        for key in _startup.SMTP_KEYS:
            monkeypatch.setenv(key, "587" if key == "SMTP_PORT" else "from-env")
        with pytest.raises(_startup.ConfigError, match="does not exist"):
            _startup.load_email_config(os.environ)
        assert _main.main([]) == 78
        assert stub_monitor == []

    def test_no_credentials_directory_is_a_config_error(self, service_env, monkeypatch):
        monkeypatch.delenv("CREDENTIALS_DIRECTORY")
        with pytest.raises(_startup.ConfigError, match="CREDENTIALS_DIRECTORY"):
            _startup.load_email_config(os.environ)

    @pytest.mark.parametrize("key", _startup.SMTP_REQUIRED_KEYS)
    @pytest.mark.parametrize("how", ["missing", "empty"])
    def test_a_missing_key_is_named_without_any_value(
        self, service_env, stub_monitor, capsys, key, how
    ):
        lines = [line for line in _CREDENTIAL.splitlines() if not line.startswith(f"{key}=")]
        if how == "empty":
            lines.append(f"{key}=")
        service_env.credential.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with pytest.raises(_startup.ConfigError) as caught:
            _startup.load_email_config(os.environ)
        assert key in str(caught.value)
        assert _main.main([]) == 78
        assert stub_monitor == []
        captured = capsys.readouterr()
        logged = str(caught.value) + captured.out + captured.err
        assert key in captured.err
        for secret in ("Very-Secret-Pw", "sender@example.test", "smtp.example.test"):
            assert secret not in logged

    def test_the_port_defaults_to_587_and_must_be_a_number(self, service_env):
        service_env.credential.write_text(_CREDENTIAL.replace("SMTP_PORT=587\n", ""), "utf-8")
        assert _startup.load_email_config(os.environ)[0]["smtp_port"] == 587
        service_env.credential.write_text(_CREDENTIAL.replace("=587", "=5x87"), "utf-8")
        with pytest.raises(_startup.ConfigError, match="SMTP_PORT") as caught:
            _startup.load_email_config(os.environ)
        assert "5x87" not in str(caught.value)

    def test_a_credential_that_is_not_utf8_is_a_config_error(self, service_env):
        service_env.credential.write_bytes(_CREDENTIAL.encode() + b"SENDER_PASSWORD=\xff\xfe\n")
        with pytest.raises(_startup.ConfigError, match="UTF-8") as caught:
            _startup.load_email_config(os.environ)
        assert "xff" not in str(caught.value)

    def test_a_manual_run_reads_the_environment_as_before(self, monkeypatch):
        monkeypatch.delenv("INVOCATION_ID", raising=False)
        for key in _startup.SMTP_KEYS:
            monkeypatch.delenv(key, raising=False)
        config, source = _startup.load_email_config(os.environ)
        assert config == {
            "smtp_server": "smtp.gmail.com",
            "smtp_port": 587,
            "sender_email": "",
            "sender_password": "",
            "recipient_email": "",
        }
        assert source == "the environment"
        monkeypatch.setenv("SENDER_EMAIL", "me@example.test")
        monkeypatch.setenv("SMTP_PORT", "465")
        config, _ = _startup.load_email_config(os.environ)
        assert config["sender_email"] == "me@example.test"
        assert config["smtp_port"] == 465


class TestCheckOption:
    @staticmethod
    def _forbidden(*args, **kwargs):
        raise AssertionError("--check must not get this far")

    def test_check_passes_without_network_email_or_state(
        self, service_env, stub_monitor, monkeypatch, capsys
    ):
        for name in ("connect", "connect_ex"):
            monkeypatch.setattr(socket.socket, name, self._forbidden)
        monkeypatch.setattr(socket, "create_connection", self._forbidden)
        monkeypatch.setattr(socket, "getaddrinfo", self._forbidden)
        monkeypatch.setattr(_main.asyncio, "run", self._forbidden)
        assert _main.main(["--check"]) == 0
        assert stub_monitor == []  # no monitor: no scraping, no email, no DB
        # Only the (empty) lock file — no seen-DB, no health state, no leftovers.
        assert os.listdir(service_env.state) == ["house-monitor.lock"]
        assert (service_env.state / "house-monitor.lock").read_text() == ""
        assert "Startup checks passed" in capsys.readouterr().out

    @pytest.mark.parametrize("broken", ["state directory", "credential", "key", "lock file"])
    def test_check_fails_on_every_gate(
        self, service_env, stub_monitor, monkeypatch, capsys, broken
    ):
        if broken == "state directory":
            monkeypatch.delenv("STATE_DIRECTORY")
        elif broken == "credential":
            service_env.credential.unlink()
        elif broken == "key":
            service_env.credential.write_text(
                _CREDENTIAL.replace("SENDER_PASSWORD=", "#SENDER_PASSWORD="), "utf-8"
            )
        else:
            (service_env.state / "house-monitor.lock").mkdir()
        assert _main.main(["--check"]) == 78
        assert stub_monitor == []
        assert "Configuration error" in capsys.readouterr().err

    def test_check_passes_while_a_monitor_is_running(self, service_env, stub_monitor):
        # The installer checks the new code before it stops the running one.
        holder = _hold_lock(service_env.state / "house-monitor.lock")
        try:
            assert _main.main(["--check"]) == 0
        finally:
            holder.close()

    def test_check_from_the_command_line(self, service_env, monkeypatch):
        def run():
            return subprocess.run(
                [sys.executable, "-B", "-m", "house_monitor.main", "--check"],
                cwd=PROJECT_ROOT,
                env=dict(os.environ),
                capture_output=True,
                text=True,
                timeout=120,
            )

        ok = run()
        assert ok.returncode == 0, ok.stderr
        assert os.listdir(service_env.state) == ["house-monitor.lock"]
        monkeypatch.delenv("STATE_DIRECTORY")
        failed = run()
        assert failed.returncode == 78
        assert "STATE_DIRECTORY" in failed.stderr


class TestNowOption:
    @pytest.mark.parametrize(
        "argv, now",
        [([], False), (["-n"], True), (["--now"], True), (["--n"], True)],
    )
    def test_main_hands_the_switch_to_the_monitor(self, service_env, stub_monitor, argv, now):
        # "--n" works too: argparse takes it as the unambiguous prefix of --now.
        assert _main.main(argv) == 0
        (monitor,) = stub_monitor
        assert monitor.run_now is now

    def test_main_ignores_the_run_now_signal_until_the_loop_takes_it(
        self, service_env, stub_monitor, monkeypatch
    ):
        # SIG_DFL would kill a monitor signalled while it is still starting.
        installed = []
        monkeypatch.setattr(_main.signal, "signal", lambda *args: installed.append(args))
        assert _main.main([]) == 0
        assert (signal.SIGUSR1, signal.SIG_IGN) in installed


def _run_loop(hm, monkeypatch, *, run_now, wait, on_wait=None, on_run=None, timeout=5.0):
    """Runs HouseMonitor.run() with everything around the loop stubbed: each
    wait for the run hour is `wait` seconds long, `on_wait(n)` is called as
    the n-th wait begins and `on_run(n)` is awaited in the n-th daily run; the
    third run ends the loop, and so does `timeout` (a cancelled run() ends as
    on SIGTERM). Returns what happened, in order."""
    events = []
    monitor = _new_monitor(hm)

    class _Session:
        async def close(self):
            events.append("closed")

    async def _nothing(*args, **kwargs):
        pass

    def _seconds_until_daily_run():
        events.append("wait")
        if on_wait:
            on_wait(events.count("wait"))
        return wait

    async def _daily_run(scrapers):
        events.append("run")
        runs = events.count("run")
        if on_run:
            await on_run(runs)
        if runs == 3:
            raise asyncio.CancelledError  # ends the endless loop
        return []

    monkeypatch.setattr(monitor, "_new_session", lambda: _Session())
    monkeypatch.setattr(monitor, "_load_db", _nothing)
    monkeypatch.setattr(monitor, "_save_db", _nothing)
    monkeypatch.setattr(monitor, "_end_of_day_check", _nothing)
    monkeypatch.setattr(monitor, "_seconds_until_daily_run", _seconds_until_daily_run)
    monkeypatch.setattr(monitor, "_daily_run", _daily_run)
    asyncio.run(asyncio.wait_for(monitor.run(run_now=run_now), timeout))
    return events


def _send_run_now_signal():
    os.kill(os.getpid(), signal.SIGUSR1)


class TestRunNowSchedule:
    def test_without_now_every_run_waits_for_the_run_hour(self, hm, monkeypatch):
        events = _run_loop(hm, monkeypatch, run_now=False, wait=0.01)
        assert events == ["wait", "run", "wait", "run", "wait", "run", "closed"]

    def test_with_now_the_first_run_starts_at_once_then_the_schedule_holds(self, hm, monkeypatch):
        events = _run_loop(hm, monkeypatch, run_now=True, wait=0.01)
        assert events == ["run", "wait", "run", "wait", "run", "closed"]

    def test_the_wait_for_the_run_hour_holds(self, hm, monkeypatch):
        events = _run_loop(hm, monkeypatch, run_now=False, wait=3600, timeout=0.5)
        assert events == ["wait", "closed"]


class TestRunNowSignal:
    def test_the_monitor_takes_sigusr1(self, hm):
        assert hm.RUN_NOW_SIGNAL == signal.SIGUSR1  # scripts/run-now sends this one

    def test_it_ends_the_wait_and_the_next_wait_holds(self, hm, monkeypatch, caplog):
        caplog.set_level(hm.NOTICE)

        def on_wait(n):
            if n == 1:
                asyncio.get_running_loop().call_later(0.05, _send_run_now_signal)

        events = _run_loop(hm, monkeypatch, run_now=False, wait=3600, on_wait=on_wait, timeout=1)
        assert events == ["wait", "run", "wait", "closed"]
        assert "SIGUSR1: run requested, starting it now." in caplog.text

    def test_it_is_ignored_during_a_run_not_kept_for_later(self, hm, monkeypatch, caplog):
        caplog.set_level(hm.NOTICE)

        async def on_run(n):
            if n == 1:
                _send_run_now_signal()
                await asyncio.sleep(0.05)  # the handler runs meanwhile

        events = _run_loop(hm, monkeypatch, run_now=True, wait=3600, on_run=on_run, timeout=1)
        assert events == ["run", "wait", "closed"]
        assert "a run is already under way, ignored" in caplog.text


class TestRunNowScript:
    """scripts/run-now, with systemctl, sudo, stat and tail replaced by stubs
    on PATH: it must signal only a running service that catches the signal."""

    SCRIPT = Path(PROJECT_ROOT) / "scripts" / "run-now"

    @pytest.fixture
    def stubs(self, tmp_path):
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        calls = tmp_path / "calls"
        for name, body in {
            "systemctl": 'echo "$FAKE_MAIN_PID"',
            "sudo": f'echo "sudo $*" >> {calls}',
            "stat": "echo 1000",
            "tail": f'echo "tail $*" >> {calls}',
        }.items():
            (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
            (bin_dir / name).chmod(0o755)

        def run(pid):
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", FAKE_MAIN_PID=str(pid))
            result = subprocess.run(
                [str(self.SCRIPT)], env=env, capture_output=True, text=True, timeout=30
            )
            made = calls.read_text().splitlines() if calls.exists() else []
            return result, made

        return run

    @staticmethod
    @contextlib.contextmanager
    def _process(catches_sigusr1):
        code = "import signal, sys, time\n"
        if catches_sigusr1:
            code += "signal.signal(signal.SIGUSR1, lambda *a: None)\n"
        code += "print('ready', flush=True)\ntime.sleep(60)\n"
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            assert proc.stdout.readline() == "ready\n"
            yield proc.pid
        finally:
            proc.kill()
            proc.wait()

    def test_it_signals_a_service_that_catches_it_then_follows_the_log(self, stubs):
        with self._process(catches_sigusr1=True) as pid:
            result, calls = stubs(pid)
        assert result.returncode == 0, result.stderr
        assert calls == [
            "sudo systemctl kill --kill-whom=main --signal=SIGUSR1 house-monitor",
            "tail -c +1001 -f /var/log/house-monitor/service.log",
        ]

    def test_it_never_signals_a_service_that_would_die_of_it(self, stubs):
        with self._process(catches_sigusr1=False) as pid:
            result, calls = stubs(pid)
        assert result.returncode == 1
        assert calls == []
        assert "sudo systemctl restart house-monitor" in result.stderr

    def test_it_never_signals_a_stopped_service(self, stubs):
        result, calls = stubs(0)
        assert result.returncode == 1
        assert calls == []
        assert "not running" in result.stderr


# ---------------------------------------------------------------------------
# Listings skipped for now (SKIP_NO_PERSIST, "reserviert") never reach the
# seen-DB: until 2026-12-23 the save after an email stored them too, so they
# stayed silent once they were free again.
# ---------------------------------------------------------------------------


class TestReservedListingsAreNotSaved:
    @pytest.fixture
    def day(self, hm, tmp_path):
        """Runs one day with the given (id, title, price) ads; returns the
        titles the monitor emailed."""
        monitor = _new_monitor(hm)
        monitor.notifier = _StubNotifier()
        monitor.data_file = str(tmp_path / "seen.json")
        now = datetime.now().isoformat()

        def run(*ads):
            listings = [
                hm.Listing(id_, title, price, f"http://example.test/{id_}", "bazar.at", now, now)
                for id_, title, price in ads
            ]
            monitor.notifier.sent.clear()
            asyncio.run(monitor._scrape_and_notify([_OkScraper(listings)]))
            bodies = "".join(body for _, body in monitor.notifier.sent)
            return [title for _, title, _ in ads if title in bodies]

        run.monitor = monitor
        return run

    NEWS = ("bazar_2", "Kleines Bauernhaus mit Garten", 40000.0)

    def test_reported_once_free_even_after_a_day_with_other_news(self, day):
        assert day(("bazar_1", "RESERVIERT Haus am Wald", 30000.0), self.NEWS) == [self.NEWS[1]]
        assert "bazar_1" not in day.monitor.seen
        assert day(("bazar_1", "Haus am Wald", 30000.0), self.NEWS) == ["Haus am Wald"]

    def test_an_entry_saved_by_the_old_bug_is_dropped(self, hm, day):
        now = datetime.now().isoformat()
        day.monitor.seen["bazar_1"] = hm.Listing(
            "bazar_1", "RESERVIERT Haus am Wald", 30000.0, "http://x", "bazar.at", now, now
        )
        assert day(("bazar_1", "RESERVIERT Haus am Wald", 30000.0)) == []
        assert day(("bazar_1", "Haus am Wald", 30000.0)) == ["Haus am Wald"]

    def test_an_ad_known_from_before_keeps_its_own_entry(self, day):
        assert day(("bazar_1", "Haus am Wald", 30000.0)) == ["Haus am Wald"]
        day.monitor.seen["bazar_1"].last_seen = "2026-12-01T15:00:00"
        day(("bazar_1", "RESERVIERT Haus am Wald", 25000.0), self.NEWS)
        entry = day.monitor.seen["bazar_1"]
        assert (entry.title, entry.price) == ("Haus am Wald", 30000.0)
        assert entry.last_seen > "2026-12-01T15:00:00"
        # Not reported a second time once free, unless its price changed.
        assert day(("bazar_1", "Haus am Wald", 30000.0), self.NEWS) == []
        assert day(("bazar_1", "Haus am Wald", 25000.0), self.NEWS) == ["Haus am Wald"]


# ---------------------------------------------------------------------------
# New ads with FEW_PICTURES_MAX (3) pictures or fewer are held back: no email,
# not saved, reported once they have more.
# ---------------------------------------------------------------------------


def _willhaben_page(pictures):
    images = [{"id": n} for n in range(pictures)]
    advert = {"advertImageList": {"advertImage": images}}
    data = json.dumps({"props": {"pageProps": {"advertDetails": advert}}})
    return f'<html><script id="__NEXT_DATA__" type="application/json">{data}</script></html>'


def _is24_page(pictures):
    ids = [f"012.0012000001Test-1700000000-{n:032x}" for n in range(pictures)]
    # Every picture is on the page in several sizes.
    return "".join(f'<img src="/small?id={id_}"><img src="/big?id={id_}">' for id_ in ids)


class TestPictureCounters:
    @pytest.mark.parametrize("pictures", [0, 1, 3, 9])
    def test_willhaben(self, pictures):
        assert PICTURE_COUNTERS["willhaben.at"](_willhaben_page(pictures)) == pictures

    @pytest.mark.parametrize("source", ["ImmoScout24", "immodirekt.at", "immobilien.net"])
    def test_is24_family_counts_each_picture_once(self, source):
        assert PICTURE_COUNTERS[source](_is24_page(2)) == 2

    def test_is24_family_counts_the_older_ids_without_a_number(self):
        page = "".join(f'<img src="/x?id=012.0012000001Test-{n:032x}">' for n in range(5))
        assert PICTURE_COUNTERS["ImmoScout24"](page) == 5

    def test_wohnnet(self):
        page = '<div aria-label="Bild 1 von 12"></div><div aria-label="Bild 2 von 12"></div>'
        assert PICTURE_COUNTERS["wohnnet.at"](page) == 12

    @pytest.mark.parametrize("source", sorted(PICTURE_COUNTERS))
    def test_a_page_without_the_expected_markup_is_unknown_not_zero(self, source):
        assert PICTURE_COUNTERS[source]("<html>redesigned</html>") is None

    def test_every_countable_source_exists(self, hm):
        assert set(PICTURE_COUNTERS) <= set(hm.SOURCE_DISPLAY_NAMES)


class TestFewPicturesHeldBack:
    TITLE = "Kleines Haus mit Garten in Musterdorf"
    NEWS = ("bazar_9", "Altes Bauernhaus am Teich", 40000.0, "bazar.at")

    @pytest.fixture
    def day(self, hm, tmp_path):
        """Runs one fetch with the given (id, title, price, source) ads;
        `pages` maps an ad's id to its page (a str, a status or an exception).
        Returns the ids of the ads whose link was emailed."""
        monitor = _new_monitor(hm)
        monitor.notifier = _StubNotifier()
        monitor.data_file = str(tmp_path / "seen.json")
        now = datetime.now().isoformat()

        def run(*ads, pages=None, pictures=None):
            run.opened = []

            class Session:
                def get(self, url, **kwargs):
                    id_ = url.rsplit("/", 1)[1]
                    run.opened.append(id_)
                    page = (pages or {})[id_]
                    if isinstance(page, Exception):
                        return _RaisingContext(page)
                    if isinstance(page, int):
                        return _FakeResponse(status=page)
                    return _FakeResponse(body=page)

            monitor.session = Session()
            listings = [
                hm.Listing(id_, title, price, f"http://example.test/{id_}", source, now, now)
                for id_, title, price, source in ads
            ]
            for listing in listings:
                listing.pictures = (pictures or {}).get(listing.id)
            monitor.notifier.sent.clear()
            asyncio.run(monitor._scrape_and_notify([_OkScraper(listings)]))
            bodies = "".join(body for _, body in monitor.notifier.sent)
            return [ad[0] for ad in ads if f"http://example.test/{ad[0]}" in bodies]

        run.monitor = monitor
        return run

    def _ad(self, id_, source, price=30000.0):
        return (id_, self.TITLE, price, source)

    @pytest.mark.parametrize("pictures, sent", [(0, []), (3, []), (4, ["wh_1"])])
    def test_the_limit(self, day, pictures, sent):
        pages = {"wh_1": _willhaben_page(pictures)}
        assert day(self._ad("wh_1", "willhaben.at"), pages=pages) == sent
        assert ("wh_1" in day.monitor.seen) == bool(sent)

    def test_reported_once_it_has_more_pictures(self, day):
        ad = self._ad("wh_1", "willhaben.at")
        # Not even the save after an email with other news stores it.
        assert day(ad, self.NEWS, pages={"wh_1": _willhaben_page(2)}) == ["bazar_9"]
        assert "wh_1" not in day.monitor.seen
        assert day(ad, self.NEWS, pages={"wh_1": _willhaben_page(2)}) == []
        assert day(ad, self.NEWS, pages={"wh_1": _willhaben_page(7)}) == ["wh_1"]
        assert day(ad, self.NEWS) == []
        assert day.opened == []

    def test_a_copy_we_cannot_count_follows_the_one_we_can(self, day):
        ads = [self._ad("bazar_1", "bazar.at"), self._ad("wh_1", "willhaben.at")]
        assert day(*ads, pages={"wh_1": _willhaben_page(2)}) == []
        assert day.monitor.seen == {}
        # With enough pictures the copy we could count goes out, not the first.
        assert day(*ads, pages={"wh_1": _willhaben_page(5)}) == ["wh_1"]
        assert set(day.monitor.seen) == {"bazar_1", "wh_1"}

    def test_one_copy_with_enough_pictures_is_enough(self, day):
        ads = [self._ad("wh_1", "willhaben.at"), self._ad("imd_1", "immodirekt.at")]
        pages = {"wh_1": _willhaben_page(2), "imd_1": _is24_page(6)}
        assert day(*ads, pages=pages) == ["imd_1"]
        assert set(day.monitor.seen) == {"wh_1", "imd_1"}

    @pytest.mark.parametrize("page", ["<html></html>", 403, asyncio.TimeoutError()])
    def test_an_unknown_count_never_holds_back(self, day, page):
        assert day(self._ad("wh_1", "willhaben.at"), pages={"wh_1": page}) == ["wh_1"]

    def test_a_source_we_cannot_count_goes_out_as_before(self, day):
        assert day(self._ad("bazar_1", "bazar.at")) == ["bazar_1"]
        assert day.opened == []

    def test_a_count_from_the_result_list_needs_no_request(self, day):
        ad = self._ad("alle_1", "alleimmobilien.at")
        assert day(ad, pictures={"alle_1": 3}) == []
        assert day(ad, pictures={"alle_1": 4}) == ["alle_1"]
        assert day.opened == []

    def test_only_new_ads_are_opened(self, hm, day):
        now = datetime.now().isoformat()
        for id_, title in (("wh_1", self.TITLE), ("bazar_5", "Haus am Bach in Beispielort")):
            day.monitor.seen[id_] = hm.Listing(id_, title, 30000.0, "http://x", "x", now, now)
        ads = [
            self._ad("wh_1", "willhaben.at", price=25000.0),  # known, cheaper now
            ("wh_2", "Haus am Bach in Beispielort", 30000.0, "willhaben.at"),  # a known copy
            ("wh_3", "RESERVIERT Haus am Hang", 31000.0, "willhaben.at"),
            ("wh_4", "Weinkeller in Musterdorf", 32000.0, "willhaben.at"),
        ]
        assert day(*ads) == ["wh_1"]
        assert day.opened == []

    def test_a_copy_from_a_same_day_retry_stays_held_back(self, day):
        pages = {"wh_1": _willhaben_page(2)}
        assert day(self._ad("wh_1", "willhaben.at"), pages=pages) == []
        assert day(self._ad("bazar_1", "bazar.at")) == []
        assert day.monitor.seen == {}

    def test_the_held_back_ads_are_forgotten_by_the_next_daily_run(self, hm, day, monkeypatch):
        day.monitor.held_back = {"wh_1": "stale"}
        monkeypatch.setattr(day.monitor, "_start_of_day", lambda: [])
        asyncio.run(day.monitor._daily_run([_OkScraper([])]))
        assert day.monitor.held_back == {}

    def test_the_count_is_not_saved(self, day):
        day(self._ad("wh_1", "willhaben.at"), pages={"wh_1": _willhaben_page(5)})
        with open(day.monitor.data_file, encoding="utf-8") as f:
            assert "pictures" not in json.load(f)["wh_1"]

    def _know(self, hm, day, *ads):
        now = datetime.now().isoformat()
        for id_, title, price, source in ads:
            url = f"http://example.test/{id_}"
            day.monitor.seen[id_] = hm.Listing(id_, title, price, url, source, now, now)

    def test_known_ads_with_few_pictures_are_forgotten(self, hm, day):
        few = self._ad("wh_1", "willhaben.at")
        few_copy = self._ad("bazar_1", "bazar.at")
        enough = ("wh_2", "Haus am Bach in Beispielort", 31000.0, "willhaben.at")
        unknown = ("wh_3", "Haus am Hang in Beispielort", 32000.0, "willhaben.at")
        uncountable = ("bazar_4", "Haus am Berg in Beispielort", 33000.0, "bazar.at")
        same_title_other_price = self._ad("gg_5", "goldgrube.at", price=39000.0)
        online = [few, few_copy, enough, unknown, uncountable, same_title_other_price]
        # A copy no longer online would hide the ad as a duplicate later.
        self._know(hm, day, *online, self._ad("dibeo_1", "dibeo.at"))
        pages = {"wh_1": _willhaben_page(3), "wh_2": _willhaben_page(4), "wh_3": 403}

        day.monitor.recheck_known = True
        assert day(*online, pages=pages) == []
        assert set(day.monitor.seen) == {"wh_2", "wh_3", "bazar_4", "gg_5"}
        with open(day.monitor.data_file, encoding="utf-8") as f:
            assert set(json.load(f)) == {"wh_2", "wh_3", "bazar_4", "gg_5"}

        day.monitor.recheck_known = False
        assert day(*online, pages=pages) == []
        assert day(*online, pages={"wh_1": _willhaben_page(8)}) == ["wh_1"]

    def test_a_known_copy_with_enough_pictures_keeps_the_ad(self, hm, day):
        ads = [self._ad("wh_1", "willhaben.at"), self._ad("imd_1", "immodirekt.at")]
        self._know(hm, day, *ads)
        day.monitor.recheck_known = True
        assert day(*ads, pages={"wh_1": _willhaben_page(2), "imd_1": _is24_page(6)}) == []
        assert set(day.monitor.seen) == {"wh_1", "imd_1"}

    def test_a_known_copy_sharing_only_the_object_id_is_forgotten_too(self, hm, day):
        few = self._ad("wh_1", "willhaben.at")
        self._know(hm, day, few, ("imd_1", "Ganz anderer Titel", 35000.0, "immodirekt.at"))
        day.monitor.seen["imd_1"].url = "http://example.test/" + "a1" * 12
        listing = day.monitor.seen["wh_1"]
        listing.url, listing.pictures = "http://other.test/" + "a1" * 12, 2
        asyncio.run(day.monitor._forget_known_with_few_pictures([listing]))
        assert day.monitor.seen == {}

    def test_a_known_ad_is_forgotten_even_if_its_price_changed(self, hm, day):
        self._know(hm, day, self._ad("wh_1", "willhaben.at"))
        day.monitor.recheck_known = True
        cheaper = self._ad("wh_1", "willhaben.at", price=25000.0)
        assert day(cheaper, pages={"wh_1": _willhaben_page(2)}) == []
        assert day.monitor.seen == {}

    def test_forgetting_is_saved_even_if_the_email_fails(self, hm, day, monkeypatch):
        ad = self._ad("wh_1", "willhaben.at")
        self._know(hm, day, ad)
        day.monitor.recheck_known = True

        async def fail(subject, body):
            return False

        monkeypatch.setattr(day.monitor.notifier, "send", fail)
        day(ad, self.NEWS, pages={"wh_1": _willhaben_page(2)})
        with open(day.monitor.data_file, encoding="utf-8") as f:
            assert json.load(f) == {}

    def test_copies_sharing_only_the_object_id_are_judged_together(self, hm, day):
        now = datetime.now().isoformat()
        url = "http://example.test/" + "a1" * 12
        few = hm.Listing("imd_1", self.TITLE, 30000.0, url, "immodirekt.at", now, now)
        more = hm.Listing("inet_1", "Anderer Titel", 31000.0, url, "immobilien.net", now, now)
        few.pictures, more.pictures = 2, 6
        judged = asyncio.run(day.monitor._judge_pictures([few, more]))
        assert judged == (set(), {"inet_1"})

    def test_known_ads_hidden_anyway_are_not_opened(self, hm, day):
        ads = [
            ("wh_1", "Weinkeller in Musterdorf", 32000.0, "willhaben.at"),
            ("wh_2", "RESERVIERT Haus am Hang", 31000.0, "willhaben.at"),
        ]
        self._know(hm, day, *ads)
        day.monitor.recheck_known = True
        assert day(*ads) == []
        assert day.opened == []
        assert "wh_1" in day.monitor.seen

    def test_known_ads_are_checked_once_when_every_source_came_through(
        self, hm, day, state_file, monkeypatch
    ):
        monkeypatch.setattr(hm, "INCOMPLETE_RETRY_DELAYS", ())
        monitor = day.monitor
        monitor.health_state_file = str(state_file)
        checked = []

        async def forget(listings):
            checked.append(len(listings))
            return False

        monkeypatch.setattr(monitor, "_forget_known_with_few_pictures", forget)
        failing = _OkScraper([])
        failing.incomplete = True
        for scraper, runs in ((failing, 1), (_OkScraper([]), 2), (_OkScraper([]), 2)):
            asyncio.run(monitor._daily_run([scraper]))
            assert len(checked) == runs
            assert monitor.recheck_known is False
