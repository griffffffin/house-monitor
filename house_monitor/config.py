"""Configuration: price filter, blacklist, per-site URLs, and email settings."""

import os
from urllib.parse import quote

# The project root (the directory above this package), from this file's own
# path — a manual run keeps its state and log here.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The state files. Their directory is resolved at startup, not here
# (house_monitor/startup.py): as a service the one writable place is the
# state directory systemd passes in STATE_DIRECTORY, on a manual run it's
# PROJECT_ROOT.
DATA_FILE_NAME = "seen-houses.json"
# One monitor per state directory: the lock lives with the state it guards.
LOCK_FILE_NAME = "house-monitor.lock"

BLACKLIST = [
    "urlaub",
    "sommerhaus",
    "badehütte",
    "reserviert",
    "stellplatz",
    "garagen",
    "weinkeller",
    "Erdkeller",
    "in Ungarn",
    "in Westungarn",
    "presshaus",
    "preßhaus",
    "waldgrundstück",
]

# Blacklisted unless the title also names one of the exceptions:
# (word, exceptions), case-insensitive substrings like BLACKLIST.
BLACKLIST_UNLESS = [
    # A cellar compartment sold on its own ("Kellerabteil in zentraler Lage",
    # "2 Kellerabteile als Lagerfläche") — but flat ads list theirs too
    # ("2-Zimmer-Wohnung mit Kellerabteil"), and those stay.
    ("kellerabteil", ("wohnung",)),
]

# Sites skipped by their ADDRESS, not their title: (postcode, street,
# title words), matched against the address that willhaben, Lystio,
# AlleImmobilien, ImmoScout24, Immodirekt, Immobilien.net, DerStandard and
# Heute.at show on their cards (Listing.location) — the postcode as a whole number, the street
# as a case-insensitive substring ("" = the whole postcode). Title words
# narrow an entry to ads whose title names one of them (case-insensitive
# substrings; () = any title), for a site whose ads give no street: the
# postcode's other ads stay. A match is stored silently like a BLACKLIST
# hit, and copies of it on portals that show no address are hidden as
# duplicates (same title + price in the same run).
SITE_BLACKLIST: list[tuple[str, str, tuple[str, ...]]] = [
    # The holiday site at Campingplatzweg, 1220 Wien: the water is shut off
    # in the whole site from November to March. The street continues into
    # Gerasdorf (2201), hence the postcode.
    ("1220", "Campingplatzweg", ()),
    # The leisure-garden site at Moserstraße, 4540 Pfarrkirchen bei Bad Hall:
    # its water runs only from about April to October, it has no power or
    # sewer connection, and permanent living is not allowed (the operator's
    # FAQ). "Moserstr" also covers the abbreviated spelling. The first few
    # houses of the street lie outside the site and would be hidden too.
    ("4540", "Moserstr", ()),
    # The campsite of 7063 Oggau am Neusiedler See: its ads say the site is
    # usable only in season and its water supply is seasonal. They name no
    # street (the site's road is "Campingplatz"), only the postcode and the
    # village, so the empty street covers the whole postcode — every ad in
    # Oggau inside the price range has been a unit of this site.
    ("7063", "", ()),
    # The Storchencamp of 7083 Purbach am Neusiedler See: closed from the end
    # of October to the beginning of April, the water is shut off in winter.
    # Most of its ads give only the postcode and the town, so the postcode
    # with the words its ads' titles use; other Purbach ads (a holiday house
    # on leased land elsewhere, vineyards) stay.
    ("7083", "", ("storchencamp", "campingplatz", "mobilheim")),
    # The campsite of 7161 St. Andrä am Zicksee and the mobile-home area next
    # to it: open only from April to mid-October, closed in winter with
    # everything shut off (private ads of the site: the water is turned off in
    # November). Its ads give only the postcode and the town, so the postcode
    # with the words its units' titles use; the houses by the lake, the
    # village and the Reihersiedlung of Apetlon (also 7161) stay.
    ("7161", "", ("mobilheim", "mobilwohnheim", "wohnmobil", "campingplatz")),
    # The leisure site of the FKK Sportliga Linz, a naturist club, at
    # Innbachstraße 1, 4072 Alkoven: the club shuts the water off in the
    # whole site for the winter, and its huts are used from April to October.
    # The street itself can't be the key: Innbachstraße runs on for about
    # 3 km past ordinary houses (nos. 2-43). The site's ads name the club in
    # their address ("Freizeitgelände der FKK Sportliga-Linz"), so the club's
    # name stands in for the street.
    ("4072", "Sportliga", ()),
    # A campsite in 3162 (the owner's request). Its ads give only the
    # postcode and the town, so the postcode with the words its units' titles
    # use. OSM shows no other campsite or allotment area in 3162, so the
    # village's other ads stay.
    ("3162", "", ("mobilheim", "camping", "kleingarten")),
]

# Listings we skip but do NOT persist to the JSON database — if a "reserved"
# listing becomes available again, we'll still notify about it next run.
SKIP_NO_PERSIST = [
    "reserviert",
]

# A new ad with this many pictures or fewer is held back: no email, not saved
# as seen, looked at again on every run and reported once it has more
# (HouseMonitor._check_pictures, pictures.py). An unknown count never holds
# an ad back.
FEW_PICTURES_MAX = 3
# With more new ads than this at once (an empty seen-DB, a long outage) the
# pictures are not counted at all: that would open hundreds of ad pages.
FEW_PICTURES_MAX_ADS = 200

# Cross-platform duplicate detection (HouseMonitor._titles_similar): a title
# shorter than this (after normalization) only counts as "similar" on an exact
# match, never as a substring. Generic one-word titles like "Mobilheim" or
# "Haus" are contained in countless unrelated titles, and at a common round
# price they silently swallowed genuinely new listings/price drops.
TITLE_SUBSTRING_MIN_LEN = 20

# Only DB entries seen within this many days count as a live cross-platform
# twin in HouseMonitor._already_seen_elsewhere. A listing that vanished
# months ago can't be a copy of one that appears (or drops its price) today;
# without this window a stale entry could hide a new listing indefinitely.
# last_seen is refreshed for every fetched listing on every run, so live
# twins always stay well inside the window.
DUPLICATE_LOOKBACK_DAYS = 60

if os.getenv("INVOCATION_ID"):  # Systemd service mode
    # Only named in the log: the service logs to stdout, which systemd
    # appends to this file (StandardOutput=append:...).
    LOG_FILE = "/var/log/house-monitor/service.log"
else:
    LOG_FILE = os.path.join(PROJECT_ROOT, "house-monitor.log")

# SMTP settings (SMTP_SERVER, SMTP_PORT, SENDER_EMAIL, SENDER_PASSWORD,
# RECIPIENT_EMAIL) are read at startup by house_monitor/startup.py: as a
# service from the systemd credential "smtp" (ImportCredential=smtp in the
# unit; systemd hands it over as the file $CREDENTIALS_DIRECTORY/smtp, one
# literal KEY=VALUE per line), on a manual run from environment variables of
# the same names.

# The daily run, and with it the main email, starts at this hour (local time).
# 16:00 until 2026-10-26, when the owner moved it to 15:00.
DAILY_RUN_HOUR = 15

# Same-day retry for sources whose fetch ended on an error (see the scrapers'
# `incomplete` flag and HouseMonitor._scrape_and_notify): wait time before
# each retry pass, in seconds. The main daily email is never delayed by this —
# only the failed sources are re-fetched, and anything new they find goes out
# in a separate follow-up email the same day.
INCOMPLETE_RETRY_DELAYS = (1800, 1800, 3600)

# --- Price filter — change here to affect ALL scrapers ---
EUR_PRICE_FROM = 3000
EUR_PRICE_TO = 70000

# used by: ImmoScout24Scraper
IMMOSCOUT_URL = (
    "https://www.immobilienscout24.at/regional/oesterreich/haus-kaufen"
    f"/geringster-preis-zuerst?primaryPriceFrom={EUR_PRICE_FROM}&primaryPriceTo={EUR_PRICE_TO}"
)

# used by: ImmiScraper
IMMI_BASE_URL = "https://immi.at"
IMMI_SEARCH_URL = (
    f"{IMMI_BASE_URL}/Immobilien-Suche"
    f"?type%5B%5D=h&offer%5B%5D=k"
    f"&price_from={EUR_PRICE_FROM}&price_to={EUR_PRICE_TO}"
    f"&sort=preis_aufsteigend"
)

# used by: BazarScraper
BAZAR_API_URL = "https://www.bazar.at/api/article/l/07-ha-ka/v"
BAZAR_PARAMS = {
    "term": "",
    "allShops": "true",
    "price.from": str(EUR_PRICE_FROM),
    "price.to": str(EUR_PRICE_TO),
    "size": "20",
    "sort": "sort.price,asc",
}

# used by: DibeoScraper
# Dibeo's own JSON API (the search page embeds its response for the first 25
# hits); the server applies the price range, `page` is 0-indexed.
DIBEO_BASE_URL = "https://www.dibeo.at"
DIBEO_API_URL = f"{DIBEO_BASE_URL}/api/realEstate/list"
DIBEO_PARAMS = {
    "category": "HAUS",
    "legalForm": "KAUF",
    "price.from": str(EUR_PRICE_FROM),
    "price.to": str(EUR_PRICE_TO),
    "sort": "id,desc",
    "size": "100",
}

# used by: FindMyHomeScraper
FINDMYHOME_BASE_URL = "https://www.findmyhome.at"
# pp=100 -> request up to 100 results per page so everything fits on one page
FINDMYHOME_URL = (
    "https://www.findmyhome.at/index.php"
    f"?id=14&1=1&module=select&land=AT&lang=de&h_e=1&prv={EUR_PRICE_FROM}&prb={EUR_PRICE_TO}&pp=100"
)

# used by: ImmoLive24Scraper
IMMOLIVE24_BASE_URL = "https://at.immolive24.com"
IMMOLIVE24_SEARCH_URL = f"{IMMOLIVE24_BASE_URL}/immobilien/search-results.html"
# Category_ID=228 -> Houses/Buy (Flynax-based portal). The first page must be
# fetched with POST, which sets the search filters in server-side session state
# keyed by PHPSESSID; subsequent pages are plain GET using the same session.
IMMOLIVE24_SEARCH_DATA = (
    "action=search&post_form_key=immobilien_quick"
    "&f%5BCategory_ID%5D=228&f%5Bbundesland%5D=0"
    f"&f%5Bkaufpreis%5D%5Bfrom%5D={EUR_PRICE_FROM}&f%5Bkaufpreis%5D%5Bto%5D={EUR_PRICE_TO}"
)

# used by: DingDongScraper
DINGDONG_BASE_URL = "https://www.ding-dong.at"
# field_kategorie_tid=5 -> House, field_miete_kauf_value=kauf -> for sale
DINGDONG_URL = (
    f"{DINGDONG_BASE_URL}/immobilien"
    "?field_inserent_value=All&field_kategorie_tid=5&field_miete_kauf_value=kauf"
    f"&field_preis_value={EUR_PRICE_FROM}&field_preis_value_1={EUR_PRICE_TO}"
    "&order=field_preis&sort=asc"
)

# used by: SonnbergerScraper
SONNBERGER_BASE_URL = "https://sonnberger.at"
# The broker's new site (since about 2026-10-28; the old sonnberger.co.at/wp
# pages redirect to it) filters server-side: houses for sale in the price
# range (both ends inclusive), cheapest first.
SONNBERGER_SEARCH_URL = (
    f"{SONNBERGER_BASE_URL}/immobilien/"
    "?sb_transaction=buy&sb_property_category=haus&sb_sort=price_asc"
)
SONNBERGER_URL = (
    f"{SONNBERGER_SEARCH_URL}&sb_price_min={EUR_PRICE_FROM}&sb_price_max={EUR_PRICE_TO}"
)

# used by: LystioScraper
LYSTIO_BASE_URL = "https://lystio.at"
LYSTIO_API_URL = "https://api.lystio.at/tenement/search"
# The site's own search filter (its category pages embed it as
# "ssrSearchPayload"): type 3 = Haus, 20 = Büro, 5 = Gewerbe — the three
# category pages the owner picked, in one query; "rent" is the purchase price
# range for rentType "buy".
LYSTIO_FILTER = {
    "type": [3, 20, 5],
    "rentType": ["buy"],
    "rent": [EUR_PRICE_FROM, EUR_PRICE_TO],
    "rentScope": "rent",
    "showPriceOnRequest": True,
    "all": True,
}
LYSTIO_PAGE_SIZE = 100
LYSTIO_PROBE_FILTER = {k: v for k, v in LYSTIO_FILTER.items() if k != "rent"}

# used by: AlleImmobilienScraper
ALLEIMMOBILIEN_BASE_URL = "https://alleimmobilien.at"
# The search API the site's /housing page calls ("propileya" is the site's
# own name in that path); the server-rendered page ignores the price, so only
# the API can be filtered.
ALLEIMMOBILIEN_API_URL = "https://api.alleimmobilien.at/search/propileya"
# categories: 8 = Haus, 47 = Sonderobjekt (mobile homes and press houses are
# filed there too) — the owner's pick. Deliberately without the page's
# equipment checkboxes (equipmentValue → "customEquips"): they keep only the
# ads whose broker ticked at least one of the chosen features, and most
# brokers tick none (2026-12-16: 42 of the 840 ads in the price range).
# countries AT: without it, ads abroad come along. Cheapest first, so the
# pages don't shift between requests.
ALLEIMMOBILIEN_SEARCH = {
    "countries": ["AT"],
    "offerType": "SELL",
    "categories": ["8", "47"],
    "priceFrom": EUR_PRICE_FROM,
    "priceTo": EUR_PRICE_TO,
    "sorting": "PRICE_ASC",
    "project": False,
}
ALLEIMMOBILIEN_PAGE_SIZE = 100  # the API's maximum (more → HTTP 400)
ALLEIMMOBILIEN_PROBE_SEARCH = {
    k: v for k, v in ALLEIMMOBILIEN_SEARCH.items() if k not in ("priceFrom", "priceTo")
}

# used by: HegerRealScraper
HEGERREAL_BASE_URL = "https://www.hegerreal.at"
# Justimmo-backed broker site, no server-side price filter parameter -> the whole
# inventory (houses/apartments/rentals) is listed on one page, filtering happens
# client-side. Rentals carry a "Miete" (rent) row instead of "Kaufpreis", so they
# naturally parse to price 0.0 and get dropped by the existing price==0 filter.
HEGERREAL_URL = f"{HEGERREAL_BASE_URL}/aktuelle-immobilien"

# used by: HeuteScraper
HEUTE_BASE_URL = "https://www.heute.at"
# objectType: 3 = Haus, 6 = Einzelhandel, 7 = Gastgewerbe, 8 = Industrie / Gewerbe,
# 10 = Sonstige / Sonderobjekte, 11 = Freizeitimmobilie gewerblich — the
# categories the owner picked. The search takes only a maximum price.
# Location: the nine Austrian federal states (f[location_or_id][] = f_<Bundesland>)
# — the search also carries foreign broker ads (Hungary, Croatia, Serbia, Sri
# Lanka, the Philippines, …), and the owner wants Austrian ones only.
HEUTE_STATES = (
    "Burgenland",
    "Kärnten",
    "Niederösterreich",
    "Oberösterreich",
    "Salzburg",
    "Steiermark",
    "Tirol",
    "Vorarlberg",
    "Wien",
)
HEUTE_SEARCH_URL = (
    f"{HEUTE_BASE_URL}/immobilien/de/immobilien-suche"
    "?f%5BobjectType%5D%5B%5D=3&f%5BobjectType%5D%5B%5D=6&f%5BobjectType%5D%5B%5D=7"
    "&f%5BobjectType%5D%5B%5D=8&f%5BobjectType%5D%5B%5D=10&f%5BobjectType%5D%5B%5D=11"
    "&f%5BbuyingType%5D=buy&f%5Bsorting%5D=price_asc"
) + "".join(f"&f%5Blocation_or_id%5D%5B%5D=f_{quote(state)}" for state in HEUTE_STATES)
HEUTE_URL = f"{HEUTE_SEARCH_URL}&f%5Bprice%5D={EUR_PRICE_TO}"

# used by: RaiffeisenScraper
RAIFFEISEN_BASE_URL = "https://www.raiffeisen-immobilien.at"
RAIFFEISEN_SEARCH_URL = (
    f"{RAIFFEISEN_BASE_URL}/en/properties"
    f"?sales_type=buy&category%5B%5D=house&price_to={EUR_PRICE_TO}&sort=price_asc"
)

# used by: ImmodirektScraper
IMMODIREKT_BASE_URL = "https://www.immodirekt.at"
IMMODIREKT_URLS = [
    f"https://www.immodirekt.at/haeuser-kaufen/oesterreich?primaryPriceFrom={EUR_PRICE_FROM}&primaryPriceTo={EUR_PRICE_TO}&sort=PRICE_ASC",
    f"https://www.immodirekt.at/geschaeftslokale-kaufen/oesterreich?primaryPriceFrom={EUR_PRICE_FROM}&primaryPriceTo={EUR_PRICE_TO}&sort=PRICE_ASC",
    f"https://www.immodirekt.at/sonstige-wohnimmobilien-kaufen/oesterreich?primaryPriceFrom={EUR_PRICE_FROM}&primaryPriceTo={EUR_PRICE_TO}&sort=PRICE_ASC",
    f"https://www.immodirekt.at/sonstige-gewerbeimmobilien-kaufen/oesterreich?primaryPriceFrom={EUR_PRICE_FROM}&primaryPriceTo={EUR_PRICE_TO}&sort=PRICE_ASC",
]

# used by: ImmobIlienNetScraper
IMMOBILIEN_NET_BASE = "https://www.immobilien.net"
IMMOBILIEN_NET_URLS = [
    f"https://www.immobilien.net/haeuser-kaufen/oesterreich?primaryPriceFrom={EUR_PRICE_FROM}&primaryPriceTo={EUR_PRICE_TO}&sort=PRICE_ASC",
    f"https://www.immobilien.net/sonstige-wohnimmobilien-kaufen/oesterreich?primaryPriceFrom={EUR_PRICE_FROM}&primaryPriceTo={EUR_PRICE_TO}&sort=PRICE_ASC",
]

# used by: ImmokralleScraper
IMMOKRALLE_BASE_URL = "https://www.immokralle.com"
IMMOKRALLE_URLS = [
    f"https://www.immokralle.com/immobilien/at?q_ty=1&q_pr_min={EUR_PRICE_FROM}&q_pr_max={EUR_PRICE_TO}&sort_by=ik_price_1&f[0]=ik_form:haus",
    f"https://www.immokralle.com/immobilien/at?q_ty=1&q_pr_min={EUR_PRICE_FROM}&q_pr_max={EUR_PRICE_TO}&sort_by=ik_price_1&f[0]=ik_form:gesch%C3%A4ftslokal",
]

# used by: OhneMaklerScraper
OHNE_MAKLER_BASE_URL = "https://www.ohne-makler.at"
OHNE_MAKLER_URLS = [
    f"https://www.ohne-makler.at/immobilien/haus-kaufen/?price_min={EUR_PRICE_FROM}&price_max={EUR_PRICE_TO}",
    f"https://www.ohne-makler.at/immobilien/lagerhalle-kaufen/?price_min={EUR_PRICE_FROM}&price_max={EUR_PRICE_TO}",
]

# used by: WillhabenScraper
WILLHABEN_BASE_URL = "https://www.willhaben.at"
WILLHABEN_URLS = [
    f"https://www.willhaben.at/iad/immobilien/haus-kaufen/haus-angebote?sort=3&PRICE_FROM={EUR_PRICE_FROM}&PRICE_TO={EUR_PRICE_TO}",
    f"https://www.willhaben.at/iad/immobilien/ferienimmobilien-kaufen/ferienimmobilien-angebote?sort=3&PRICE_FROM={EUR_PRICE_FROM}&PRICE_TO={EUR_PRICE_TO}",
]

# used by: FindheimScraper
FINDHEIM_BASE_URL = "https://findheim.at"
FINDHEIM_URL = (
    "https://findheim.at/de/immobilien"
    "?f%5BbuyRentAll%5D=buy"
    f"&f%5BpriceTo%5D={EUR_PRICE_TO}"
    "&f%5Btypes%5D%5B%5D=house"
    "&f%5Btypes%5D%5B%5D=commercial_leisure"
    "&sort=priceAsc"
)

# used by: WohnnetScraper
WOHNNET_BASE_URL = "https://www.wohnnet.at"
WOHNNET_URL = (
    f"https://www.wohnnet.at/immobilien/haeuser"
    f"?intention=kauf&preis={EUR_PRICE_FROM}-{EUR_PRICE_TO}&sortierung=guenstigste-zuerst"
)

# used by: DerStandardScraper
DERSTANDARD_BASE_URL = "https://immobilien.derstandard.at"
DERSTANDARD_URL = (
    f"https://immobilien.derstandard.at/suche/oesterreich/kaufen-haus"
    f"?priceFrom={EUR_PRICE_FROM}&priceTo={EUR_PRICE_TO}&sorting=priceAscending"
)

# used by: ImmobilienDeScraper
IMMOBILIEN_DE_BASE_URL = "https://www.immobilien.de"
# Rebuilt on Next.js in 2026; read through its documented public REST API
# (/api/docs) — the Austria page only server-renders the 24 newest houses and
# ignores every query parameter. POST {API}/estates/search with this filter;
# the server applies the price range and paginates by cursor.
IMMOBILIEN_DE_API_URL = f"{IMMOBILIEN_DE_BASE_URL}/api/rest"
IMMOBILIEN_DE_SEARCH = {
    "category": "ausland",
    "objectKind": "haus",
    "marketingType": "kauf",
    "country": "at",
    "priceMin": EUR_PRICE_FROM,
    "priceMax": EUR_PRICE_TO,
    "sort": "newest",
    "limit": 50,
}

# used by: GoldgrubeScraper
GOLDGRUBE_BASE_URL = "https://www.goldgrube.at"
GOLDGRUBE_URLS = [
    "https://www.goldgrube.at/immobilien/haeuser-kaufen/1201.html",
    "https://www.goldgrube.at/immobilien/ferienimmobilien-kaufen/1211.html",
    "https://www.goldgrube.at/immobilien/gewerbeimmobilien-kaufen/1209.html",
]

# ---------------------------------------------------------------------------
# Daily source health check (house_monitor/health.py)
# ---------------------------------------------------------------------------
# Alert by email once a source has looked broken on this many consecutive
# daily checks; repeated every day while it stays broken.
HEALTH_MIN_CONSECUTIVE = 2
# Consecutive-failure counters + the date of the last check, kept next to the
# seen-DB (in the state directory) so a service restart doesn't reset the streak.
HEALTH_STATE_FILE_NAME = "health-check-state.json"
# A probe that errors is retried this many times, this many seconds apart.
HEALTH_PROBE_ATTEMPTS = 3
HEALTH_PROBE_RETRY_DELAY = 5.0
# A sharp drop: today's count below HEALTH_DROP_RATIO × the median of the
# source's previous HEALTH_DROP_WINDOW days (needs HEALTH_DROP_MIN_HISTORY days
# and a median of at least HEALTH_DROP_MIN_MEDIAN). Calibrated on the Aug–Oct
# 2026 daily counts: it caught the ImmoScout24 breakage three days in and a
# three-day FindMyHome outage, with no false alarm (0.5 added two).
HEALTH_DROP_RATIO = 0.4
HEALTH_DROP_MIN_MEDIAN = 5
HEALTH_DROP_WINDOW = 14
HEALTH_DROP_MIN_HISTORY = 7
# Sources whose site reports its own total: fewer items received than this
# share of it means pages went missing.
HEALTH_COVERAGE_MIN_RATIO = 0.8

# Probe targets: page 1 of each source's search WITHOUT the price range.
# The real search URLs carry 3000-70000 € server-side, so a working site can
# legitimately return 0 results there for weeks; the unfiltered page can't be
# empty unless the site or our parser broke. Sources whose normal URL has no
# server-side price filter (Goldgrube, HegerReal) reuse it.
IMMOSCOUT_PROBE_URL = (
    "https://www.immobilienscout24.at/regional/oesterreich/haus-kaufen/geringster-preis-zuerst"
)
DIBEO_PROBE_PARAMS = {k: v for k, v in DIBEO_PARAMS.items() if not k.startswith("price.")}
FINDMYHOME_PROBE_URL = (
    "https://www.findmyhome.at/index.php?id=14&1=1&module=select&land=AT&lang=de&h_e=1&pp=100"
)
WILLHABEN_PROBE_URL = "https://www.willhaben.at/iad/immobilien/haus-kaufen/haus-angebote?sort=3"
FINDHEIM_PROBE_URL = (
    "https://findheim.at/de/immobilien"
    "?f%5BbuyRentAll%5D=buy"
    "&f%5Btypes%5D%5B%5D=house"
    "&f%5Btypes%5D%5B%5D=commercial_leisure"
    "&sort=priceAsc"
)
# Default sort: Wohnnet also lists foreign (mostly German) properties, and its
# cheapest-first page 1 is entirely German ones, which _parse_cards skips by
# design — the probe would look broken even though the parser works.
WOHNNET_PROBE_URL = "https://www.wohnnet.at/immobilien/haeuser?intention=kauf"
DERSTANDARD_PROBE_URL = (
    "https://immobilien.derstandard.at/suche/oesterreich/kaufen-haus?sorting=priceAscending"
)
IMMODIREKT_PROBE_URL = "https://www.immodirekt.at/haeuser-kaufen/oesterreich?sort=PRICE_ASC"
RAIFFEISEN_PROBE_URL = (
    f"{RAIFFEISEN_BASE_URL}/en/properties?sales_type=buy&category%5B%5D=house&sort=price_asc"
)
OHNE_MAKLER_PROBE_URL = "https://www.ohne-makler.at/immobilien/haus-kaufen/"
IMMOBILIEN_NET_PROBE_URL = "https://www.immobilien.net/haeuser-kaufen/oesterreich?sort=PRICE_ASC"
IMMOKRALLE_PROBE_URL = (
    "https://www.immokralle.com/immobilien/at?q_ty=1&sort_by=ik_price_1&f[0]=ik_form:haus"
)
IMMI_PROBE_URL = (
    f"{IMMI_BASE_URL}/Immobilien-Suche?type%5B%5D=h&offer%5B%5D=k&sort=preis_aufsteigend"
)
# Bazar keeps price.from: sorted ascending without it, the first page is all
# 0 € "Fixpreis" ads, which would read as an unparseable price.
BAZAR_PROBE_PARAMS = {k: v for k, v in BAZAR_PARAMS.items() if k != "price.to"}
IMMOBILIEN_DE_PROBE_SEARCH = {
    k: v for k, v in IMMOBILIEN_DE_SEARCH.items() if not k.startswith("price")
}
IMMOLIVE24_PROBE_DATA = (
    "action=search&post_form_key=immobilien_quick&f%5BCategory_ID%5D=228&f%5Bbundesland%5D=0"
)
DINGDONG_PROBE_URL = (
    f"{DINGDONG_BASE_URL}/immobilien"
    "?field_inserent_value=All&field_kategorie_tid=5&field_miete_kauf_value=kauf"
    "&order=field_preis&sort=asc"
)
SONNBERGER_PROBE_URL = SONNBERGER_SEARCH_URL
HEUTE_PROBE_URL = HEUTE_SEARCH_URL
