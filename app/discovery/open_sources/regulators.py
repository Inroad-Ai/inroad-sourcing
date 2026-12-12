"""Procurement source that is free and needs no key: EU TED (winners of IT
contracts). Pure: builds the requests and parses the bodies.

These name companies, not websites; every lead is keyed by its normalised
name, so the same company seen twice is one lead."""

from __future__ import annotations

import json
from datetime import date, timedelta

from app.discovery.open_sources._common import load_json, name_key, text
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource

# ---------------------------------------------------------------- EU TED
# api.ted.europa.eu v3 search, EU open data (reuse allowed). Contract award
# notices for IT services (CPV 72000000) and software packages (48000000).
TED_HOST = "api.ted.europa.eu"
TED_URL = f"https://{TED_HOST}/v3/notices/search"
TED_CPV = ("72000000", "48000000")
TED_LOOKBACK_DAYS = 7
TED_PAGE_SIZE = 100
TED_MAX_PAGES = 5
TED_FIELDS = ["publication-number", "publication-date", "winner-name", "winner-country"]


def ted_pages(today: date) -> list[Page]:
    since = (today - timedelta(days=TED_LOOKBACK_DAYS)).strftime("%Y%m%d")
    return [
        Page(
            url=TED_URL,
            query=cpv,
            page_size=TED_PAGE_SIZE,
            json_body=json.dumps(
                {
                    "query": (
                        f"classification-cpv={cpv} AND publication-date>={since} "
                        "AND notice-type=can-standard"
                    ),
                    "fields": TED_FIELDS,
                    "limit": TED_PAGE_SIZE,
                    "page": page,
                }
            ).encode(),
        )
        for cpv in TED_CPV
        for page in range(1, TED_MAX_PAGES + 1)
    ]


def _first_language(value: object) -> list[str]:
    """TED gives names per language ({"slv": ["Acme d.o.o."]}); one language is enough."""
    if isinstance(value, dict):
        for names in value.values():
            if isinstance(names, list):
                return [text(n) for n in names if text(n)]
    return []


def ted_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "TED")
    if not isinstance(data, dict) or not isinstance(data.get("notices"), list):
        raise OpenSourceParseError("unexpected TED body")
    winners: dict[str, RegisterEntry] = {}
    for notice in data["notices"]:
        notice = notice or {}
        countries = notice.get("winner-country") or []
        for name in _first_language(notice.get("winner-name")):
            key = name_key(name)
            if key in winners:
                continue
            winners[key] = RegisterEntry(
                source=RegisterSource.EU_TED,
                external_id=key,
                company_name=name,
                country="",  # TED gives ISO 3166-1 alpha-3; kept as is below
                industry_hint="EU public IT contract winner",
                raw_data={
                    "notice": notice.get("publication-number"),
                    "published": notice.get("publication-date"),
                    "winner_country_alpha3": countries[0] if countries else None,
                },
            )
    return ParsedPage(list(winners.values()), len(data["notices"]))


EU_TED = OpenSource(
    source=RegisterSource.EU_TED,
    host=TED_HOST,
    licence="EU open data (TED reuse policy)",
    pages=ted_pages,
    parse=ted_parse,
)
