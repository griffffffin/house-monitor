# house-monitor

[![Tests](https://github.com/griffffffin/house-monitor/actions/workflows/tests.yml/badge.svg)](https://github.com/griffffffin/house-monitor/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)](.python-version)

An asyncio-based Python scraper that watches 19 Austrian real-estate websites for cheap houses and emails a summary whenever a new listing appears or an existing one drops in price.

## Why this exists

I was house-hunting in Austria and got tired of manually refreshing a dozen different real-estate sites every day, each with its own filters, its own quirks, and no unified way to see "what's new since yesterday." So I built a scraper that does it for me, runs unattended on a Raspberry Pi, and only bothers me by email when there's actually something worth looking at.

It's grown into a small but genuinely useful piece of infrastructure: it's been running in production for months, has caught real price drops, and has survived several of the target sites redesigning their HTML out from under it.

## What it does

- Scrapes 19 independent, heterogeneous real-estate sites (plain server-rendered HTML, React/Next.js SSR JSON blobs, a Drupal Views table, a WordPress/Houzez theme, a JSON REST API, session-based pagination, and more) behind one common interface
- Filters by price range and a configurable blacklist (e.g. holiday homes, reserved listings)
- Holds back a new listing with three pictures or fewer until it has more
- Detects both **new** listings and **price changes** on listings it's already seen
- Cross-platform duplicate detection — the same house is often listed on more than one site; a fuzzy title+price match avoids emailing about it twice
- Sends a single, grouped-by-source email summary instead of one email per listing
- Persists what it's seen to a local JSON file with corruption-tolerant loading and atomic (crash-safe) writes

## Architecture

Originally a single ~3000-line script, later split into a proper package for maintainability:

```
house_monitor/
├── models.py         # Listing dataclass + shared parsing helpers (price parsing, encoding fallback)
├── config.py         # price filter, blacklist, per-site URLs
├── startup.py        # startup checks: state directory, lock file, mail settings
├── logging_setup.py  # a custom log level that keeps interactive console output readable
├── email_notifier.py # SMTP sending
├── scrapers/          # one file per site, each exposing an async fetch_listings()
├── monitor.py         # orchestrates scrapers, dedupe, email, persistence
└── main.py             # entry point (startup checks, file lock, asyncio.run; --check)

tests/                 # 68 unit tests, no network calls (see Tests below)
scripts/               # live_smoke_check.py — the real-network counterpart to the tests
                       # check_pinned_deps.py — installed versions vs. the pins (run on the Pi)
```

### A few things worth pointing out

- **All 19 scrapers run concurrently** via `asyncio.gather(..., return_exceptions=True)`. They used to run sequentially — switching to concurrent execution cut the total run time from several minutes to well under one, and as a side effect, one scraper throwing an exception (a site going down, a layout change) no longer takes down the whole run; that source is just skipped for that cycle, logged, and the rest continue normally.
- **Resilient persistence**: a single corrupted entry in the JSON database doesn't wipe out the whole thing (it's loaded line-by-line with per-entry error handling), and writes go to a temp file followed by an atomic `os.replace()`, so a crash or power loss mid-write can't leave a truncated database.
- **Two-tier logging**: a custom `NOTICE` log level sits between `INFO` and `WARNING`. When run interactively, the console only shows `NOTICE`+ (start/stop, per-source result counts, email outcome) in a compact, column-aligned format — the noisy page-by-page scraping detail still goes to the log file in full, for when you actually need to debug something.
- **68 unit tests**, no network calls or real email sends — pure parsing/filtering/serialization logic, including a dedicated HTML/JSON-fixture parsing test for every one of the 19 scrapers, plus regression tests for HTML-structure changes on specific sites that broke silently in the past.

## Running it

```bash
pip install -r requirements.txt
```

(or `pip install .` / `pip install -e .` — the project has proper `pyproject.toml` packaging metadata and exposes a `house-monitor` console script; production doesn't pip-install at all: the systemd unit runs `python3 -m house_monitor.main` against the deployed package, with the dependencies from the Pi's system Python. `requirements.txt` pins exactly the versions the Pi's apt packages provide, so a dev venv runs what production runs, see [Pins = the Pi's packages](#pins--the-pis-packages))

Set the following environment variables (see `.env.example`):

```
SMTP_SERVER=smtp.gmail.com
SMTP_PORT=587
SENDER_EMAIL=you@example.com
SENDER_PASSWORD=your-app-password
RECIPIENT_EMAIL=you@example.com
```

Then:

```bash
python3 -m house_monitor.main
```

Run by hand like this, the monitor keeps its state (`seen-houses.json`, `health-check-state.json`, the lock file) in the project root. As a systemd service it expects a sandboxed unit instead: the state in the directory systemd passes in `STATE_DIRECTORY` (`StateDirectory=`), the only writable place, and the same five settings as `KEY=VALUE` lines in the systemd credential `smtp` (`ImportCredential=smtp`, read as `$CREDENTIALS_DIRECTORY/smtp`, values taken literally). If either is missing it exits with code 78 (`EX_CONFIG`) — pair it with `RestartPreventExitStatus=78`. `python3 -m house_monitor.main --check` runs only these startup checks and exits with 0 or 78, without touching the network.

Price range, blacklist words, and the schedule are all configured in `house_monitor/config.py`.

## Tests

```bash
python3 -m pytest tests/ -v
```

Every scraper has a unit test that feeds it a hand-built HTML (or JSON, for the API-based ones) fixture and checks the extracted id/title/url/price. These are pure unit tests, though — no real network calls — so they verify parsing logic against a known structure, they can't detect a live site changing its HTML out from under the scraper. That's a real, deliberate limitation: it's happened before (see `CLAUDE.md` for the Findheim incident, where a site redesign caused months of silent zero-result runs before anyone noticed) and would only be caught by noticing an unexpectedly quiet source in production, then adding a regression test for the new structure.

### Live smoke check

```bash
python3 -m scripts.live_smoke_check
```

Runs every scraper for real, against the live sites, with no price/blacklist filtering and no email/database side effects — just a per-source result count, sorted so 0-result (or errored) sources float to the top. This is the counterpart to the unit tests above: it's network-dependent and a 0 doesn't always mean "broken" (most scrapers also apply their own internal price-range filter, so it can just as easily mean "nothing in range right now"), but it's the fastest way to sanity-check all 19 sources at once when something feels off, instead of checking them one by one by hand.

It also runs on a [weekly schedule](.github/workflows/live-check.yml) (Mondays, plus on-demand via the Actions tab) — the workflow only fails on an actual fetch error, not a clean 0-result, since distinguishing "broken" from "no inventory right now" needs a human judgment call either way (see the module docstring). A 0-result source still shows up in the job summary, just without failing the run by itself.

### Dev tooling

```bash
pip install -r requirements-dev.txt
black house_monitor/ tests/
ruff check house_monitor/ tests/
mypy house_monitor/
```

...or via the `Makefile`:

```bash
make install-dev
make check   # test + lint + typecheck + format --check, all in one go
```

CI runs the test suite on one Python version, the one production runs (3.14, read from `.python-version`), with the pinned dependencies, after first checking that the installed versions really are the pinned ones; plus a separate lint job (formatting/lint/type-check).

Optionally, install the [pre-commit](https://pre-commit.com/) hooks to run the same checks automatically before every commit, instead of only in CI:

```bash
pip install pre-commit
pre-commit install
```

Dependency updates for the dev tools and the CI workflow's own actions are handled by [Dependabot](.github/dependabot.yml), which opens a PR automatically on a weekly schedule. The runtime pins are deliberately left out of it: they follow the Pi's apt packages, not PyPI (see below).

### Pins = the Pi's packages

Production runs the Raspberry Pi's `/usr/bin/python3` with its apt packages (`python3-aiohttp`, `python3-bs4`, `python3-lxml`, `python3-aiofiles`, ...), not a venv. `requirements.txt` pins exactly those versions, the transitive ones (`yarl`, `multidict`, `soupsieve`, ...) included, plus `aiodns`: the code never imports it, but because it is installed, aiohttp resolves names through c-ares instead of `getaddrinfo`. `.python-version` names that Python, so a dev venv and CI test what actually runs. `requirements.txt` holds only what the service needs; pytest is in `requirements-dev.txt`. When the Pi's packages change (an apt upgrade), this check notices — run it on the Pi with the system Python:

```bash
/usr/bin/python3 -s scripts/check_pinned_deps.py
```

It compares every pin with the installed version and the interpreter with `.python-version`, flags a package aiohttp would pick up by itself (aiodns, Brotli, brotlicffi, backports.zstd) that is installed but not pinned — so a later `apt install python3-brotli` can't change aiohttp's behaviour unnoticed —, and exits non-zero on any difference (CI runs it too, against its own install; `make check-deps` locally). The fix is then to move the pins to the new versions (and run the tests and the live smoke check on them), not the other way round. Limits: a Debian/Ubuntu-only change that keeps the upstream version (a security backport such as `+esm1`, a rebuild) has nothing pip could pin, so it doesn't show; `cffi` (needed by `pycares`) can't be pinned, since the Pi has only its backend module, without package metadata; and `multidict`/`propcache` at these versions have no prebuilt wheels for Python 3.14 on PyPI, so pip builds them from source, which (checked on an x86 laptop) gives their pure-Python implementations, while the Pi runs their C extensions.

## Sample output

Compact console output from a manual run (`NOTICE`-level: milestones only, per-source counts, email outcome — full page-by-page detail goes to the log file instead):

![Console output from a manual run](docs/images/console-demo.png)

The email itself is a single list ordered by price (new listings first, then price changes), with the source shown inline per listing. The real emails are in Hungarian (the owner's language) - this is the same layout translated to English:

```
1. Cozy house with garden (Sonnberger)
   Price: 45 000 €
   Link: https://sonnberger.co.at/wp/immobilien/...

2. Modern family home near the lake (Dibeo)
   Price: 68 000 €
   Link: https://dibeo.at/expose/...
```

## A note on how this was built

This project was developed with heavy use of [Claude Code](https://claude.com/claude-code) as a pair-programming tool — the `.claude/` directory and `CLAUDE.md` in this repo are left in intentionally, as a record of that workflow (project-specific context, conventions, and gotchas that got fed back into future sessions).
