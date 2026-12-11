"""Platform and domain feeds that are free and need no key: the iTunes Search
API (app developers with a seller website), the yc-oss mirror of Y
Combinator's public directory, and WhoisDS's free daily list of newly
registered domains. Pure: builds the requests and parses the bodies.

All three give a website, so every lead carries a domain."""

from __future__ import annotations

import base64
import re
from datetime import date, timedelta
from urllib.parse import urlencode

from app.discovery.open_sources._common import (
    load_json,
    parse_day,
    read_zip_member,
    site,
    text,
    within,
)
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource

# ---------------------------------------------------------------- iTunes Search API
# itunes.apple.com/search, no key (about 20 calls a minute). Keeps apps first
# released in the last year whose seller lists its own website.
ITUNES_HOST = "itunes.apple.com"
ITUNES_URL = f"https://{ITUNES_HOST}/search"
ITUNES_TERMS = (
    "startup",
    "saas",
    "b2b",
    "developer tools",
    "fintech",
    "ai assistant",
    "productivity",
)
ITUNES_LOOKBACK_DAYS = 365


def itunes_pages(today: date) -> list[Page]:
    return [
        Page(
            url=f"{ITUNES_URL}?"
            + urlencode({"term": term, "entity": "software", "country": "us", "limit": 200})
        )
        for term in ITUNES_TERMS
    ]


def itunes_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "iTunes")
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise OpenSourceParseError("unexpected iTunes body")
    sellers: dict[str, RegisterEntry] = {}
    for app in data["results"]:
        app = app or {}
        domain = site(app.get("sellerUrl"))
        seller, artist_id = text(app.get("sellerName")), text(app.get("artistId"))
        if not domain or not seller or not artist_id or artist_id in sellers:
            continue
        if not within(parse_day(app.get("releaseDate")), today, ITUNES_LOOKBACK_DAYS):
            continue
        sellers[artist_id] = RegisterEntry(
            source=RegisterSource.ITUNES_APPS,
            external_id=artist_id,
            company_name=seller,
            country="",  # the App Store storefront, not the seller's country
            industry_hint=text(app.get("primaryGenreName")) or None,
            raw_data={"app": app.get("trackName"), "released": app.get("releaseDate")},
            domain=domain,
        )
    return ParsedPage(list(sellers.values()), len(data["results"]))


ITUNES_APPS = OpenSource(
    source=RegisterSource.ITUNES_APPS,
    host=ITUNES_HOST,
    licence="Apple iTunes Search API terms",
    pages=itunes_pages,
    parse=itunes_parse,
    # The iTunes Search API allows about 20 calls a minute.
    min_interval_seconds=3.2,
)

# ---------------------------------------------------------------- WhoisDS new domains
# whoisds.com free daily list of newly registered domains ("may be reused,
# including for commercial purposes"). Very noisy, so only startup-style
# endings and plausible brand names are kept.
WHOISDS_HOST = "www.whoisds.com"
WHOISDS_URL = f"https://{WHOISDS_HOST}/whois-database/newly-registered-domains/{{token}}/nrd"
WHOISDS_TLDS = ("ai", "io", "app", "dev", "tech")
_BRAND = re.compile(r"^[a-z][a-z0-9]{1,18}(-[a-z0-9]{2,12})?$")


def whoisds_pages(today: date) -> list[Page]:
    day = (today - timedelta(days=1)).isoformat()  # today's list is published tomorrow
    token = base64.b64encode(f"{day}.zip".encode()).decode()
    return [Page(url=WHOISDS_URL.format(token=token))]


def whoisds_parse(body: bytes, today: date) -> ParsedPage:
    lines = read_zip_member(body, ".txt", "WhoisDS").splitlines()
    day = (today - timedelta(days=1)).isoformat()
    entries: list[RegisterEntry] = []
    for line in lines:
        domain = line.strip().lower()
        label, _, tld = domain.rpartition(".")
        if tld not in WHOISDS_TLDS or "." in label or sum(c.isdigit() for c in label) > 3:
            continue
        if not _BRAND.match(label):
            continue
        entries.append(
            RegisterEntry(
                source=RegisterSource.WHOISDS_DOMAINS,
                external_id=domain,
                company_name=label,
                country="",
                industry_hint=f".{tld} domain",
                raw_data={"registered_on": day},
                domain=domain,
            )
        )
    return ParsedPage(entries, len(lines))


WHOISDS_DOMAINS = OpenSource(
    source=RegisterSource.WHOISDS_DOMAINS,
    host=WHOISDS_HOST,
    licence="WhoisDS free list (reuse allowed)",
    pages=whoisds_pages,
    parse=whoisds_parse,
)
