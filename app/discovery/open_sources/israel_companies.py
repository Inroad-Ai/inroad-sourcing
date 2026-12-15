"""Israel's register of companies (data.gov.il), free and keyless. Pure:
builds the requests and parses the bodies. Keeps only new, active Israeli
companies with a tech-looking name or description (the register has no
activity code)."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from app.discovery.open_sources._common import dig, load_json, text, within
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource, looks_like_tech

ISRAEL_SOURCE = RegisterSource.ISRAEL_COMPANIES

# ---------------------------------------------------------------- Israel
# data.gov.il CKAN datastore, the Registrar of Companies' full list, refreshed
# daily (Israel Government open data terms, free reuse with attribution).
# Field names are Hebrew. The incorporation date is text (dd/mm/yyyy), so the
# request lists each recent day as an exact-match filter value.
ISRAEL_HOST = "data.gov.il"
ISRAEL_URL = f"https://{ISRAEL_HOST}/api/3/action/datastore_search"
ISRAEL_RESOURCE_ID = "f004176c-b85f-4542-8901-7b3176f9a054"
ISRAEL_LOOKBACK_DAYS = 14
ISRAEL_PAGE_SIZE = 500
ISRAEL_MAX_PAGES = 8

IL_NUMBER = "מספר חברה"
IL_NAME = "שם חברה"
IL_NAME_EN = "שם באנגלית"
IL_TYPE = "סוג תאגיד"
IL_STATUS = "סטטוס חברה"
IL_DESCRIPTION = "תאור חברה"
IL_PURPOSE = "מטרת החברה"
IL_INCORPORATED = "תאריך התאגדות"
IL_CITY = "שם עיר"
IL_DATE_FORMAT = "%d/%m/%Y"
IL_ACTIVE = "פעילה"  # status: active
IL_ISRAELI = "ישראלית"  # type prefix: an Israeli (not foreign) company
# Hebrew tech stems, matched as substrings so prefixed forms (ו-, ה-, ב-) count:
# technolog-, software, cyber, artificial intelligence, digital.
IL_TECH_STEMS = ("טכנולוג", "תוכנה", "סייבר", "בינה מלאכותית", "דיגיטל")


def israel_days(today: date) -> list[str]:
    return [
        (today - timedelta(days=offset)).strftime(IL_DATE_FORMAT)
        for offset in range(ISRAEL_LOOKBACK_DAYS + 1)
    ]


def israel_pages(today: date) -> list[Page]:
    filters = json.dumps(
        {IL_INCORPORATED: israel_days(today), IL_STATUS: IL_ACTIVE}, ensure_ascii=False
    )
    return [
        Page(
            url=f"{ISRAEL_URL}?"
            + urlencode(
                {
                    "resource_id": ISRAEL_RESOURCE_ID,
                    "filters": filters,
                    "sort": f"{IL_NUMBER} asc",
                    "limit": ISRAEL_PAGE_SIZE,
                    "offset": page * ISRAEL_PAGE_SIZE,
                }
            ),
            query="recent",
            page_size=ISRAEL_PAGE_SIZE,
        )
        for page in range(ISRAEL_MAX_PAGES)
    ]


def _israel_tech(english: str, *hebrew: str) -> bool:
    return looks_like_tech(english) or any(
        stem in part for part in hebrew for stem in IL_TECH_STEMS
    )


def _israel_day(value: object) -> date | None:
    try:
        return datetime.strptime(text(value), IL_DATE_FORMAT).date()
    except ValueError:
        return None


def israel_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "Israeli register")
    records = dig(data, "result", "records")
    if (
        not isinstance(data, dict)
        or data.get("success") is not True
        or not isinstance(records, list)
    ):
        raise OpenSourceParseError("unexpected Israeli register body")
    entries: list[RegisterEntry] = []
    for record in records:
        if not isinstance(record, dict) or text(record.get(IL_STATUS)) != IL_ACTIVE:
            continue
        if not text(record.get(IL_TYPE)).startswith(IL_ISRAELI):
            continue  # foreign companies registering a branch
        number = text(record.get(IL_NUMBER))
        # The register writes a Hebrew double quote (as in בע"מ) as "~".
        hebrew = text(record.get(IL_NAME)).replace("~", '"')
        english = text(record.get(IL_NAME_EN))
        description = text(record.get(IL_DESCRIPTION))
        incorporated = _israel_day(record.get(IL_INCORPORATED))
        if not number or not (english or hebrew):
            continue
        if not within(incorporated, today, ISRAEL_LOOKBACK_DAYS):
            continue
        if not _israel_tech(english, hebrew, description, text(record.get(IL_PURPOSE))):
            continue
        entries.append(
            RegisterEntry(
                source=ISRAEL_SOURCE,
                external_id=number,
                company_name=english or hebrew,
                country="IL",
                region=text(record.get(IL_CITY)) or None,
                industry_hint=description or None,
                raw_data={
                    "incorporated_on": incorporated.isoformat() if incorporated else None,
                    "hebrew_name": hebrew or None,
                    "type": text(record.get(IL_TYPE)) or None,
                },
            )
        )
    return ParsedPage(entries, len(records))


ISRAEL_COMPANIES = OpenSource(
    source=ISRAEL_SOURCE,
    host=ISRAEL_HOST,
    licence="Israel Government open data (data.gov.il terms of use)",
    pages=israel_pages,
    parse=israel_parse,
)
