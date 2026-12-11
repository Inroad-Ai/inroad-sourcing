"""Identity, funding and grant sources that are free and need no key: GLEIF
(new legal-entity identifiers), EU CORDIS (Horizon Europe participants) and
USAspending (US federal contracts). Pure: builds the requests and parses the
bodies."""

from __future__ import annotations

import json
from datetime import date, timedelta
from urllib.parse import urlencode

from app.discovery.open_sources._common import (
    csv_rows,
    dig,
    load_json,
    name_key,
    parse_day,
    read_zip_member,
    site,
    text,
    within,
)
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource, looks_like_tech

# ---------------------------------------------------------------- GLEIF
# api.gleif.org, CC0. A new LEI is an early sign of a new business. GLEIF has
# no industry field, so only general entities with a tech-looking name are kept.
GLEIF_HOST = "api.gleif.org"
GLEIF_URL = f"https://{GLEIF_HOST}/api/v1/lei-records"
GLEIF_PAGE_SIZE = 200
GLEIF_MAX_PAGES = 10
GLEIF_LOOKBACK_DAYS = 3


def gleif_pages(today: date) -> list[Page]:
    return [
        Page(
            url=f"{GLEIF_URL}?"
            + urlencode(
                {
                    "sort": "-registration.initialRegistrationDate",
                    "page[size]": GLEIF_PAGE_SIZE,
                    "page[number]": page,
                }
            ),
            query="newest",
            page_size=GLEIF_PAGE_SIZE,
        )
        for page in range(1, GLEIF_MAX_PAGES + 1)
    ]


def gleif_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "GLEIF")
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise OpenSourceParseError("unexpected GLEIF body")
    entries: list[RegisterEntry] = []
    for record in data["data"]:
        entity = dig(record, "attributes", "entity") or {}
        registration = dig(record, "attributes", "registration") or {}
        if entity.get("status") != "ACTIVE" or entity.get("category") not in (None, "GENERAL"):
            continue  # funds, branches and lapsed entities
        if not within(
            parse_day(registration.get("initialRegistrationDate")), today, GLEIF_LOOKBACK_DAYS
        ):
            continue
        lei, name = text(dig(record, "attributes", "lei")), text(dig(entity, "legalName", "name"))
        if not lei or not name or not looks_like_tech(name):
            continue
        hq = entity.get("headquartersAddress") or {}
        entries.append(
            RegisterEntry(
                source=RegisterSource.GLEIF_LEI,
                external_id=lei,
                company_name=name,
                country=text(hq.get("country")) or text(entity.get("jurisdiction"))[:2],
                region=text(hq.get("city")) or None,
                raw_data={
                    "created_on": entity.get("creationDate"),
                    "lei_issued_on": registration.get("initialRegistrationDate"),
                    "registered_as": entity.get("registeredAs"),
                },
            )
        )
    return ParsedPage(entries, len(data["data"]))


GLEIF_LEI = OpenSource(
    source=RegisterSource.GLEIF_LEI,
    host=GLEIF_HOST,
    licence="CC0 1.0",
    pages=gleif_pages,
    parse=gleif_parse,
    # GLEIF allows 60 requests a minute.
    min_interval_seconds=1.1,
)

# ---------------------------------------------------------------- EU CORDIS
# cordis.europa.eu Horizon Europe bulk CSV (~38 MB zip, CC BY 4.0). Keeps the
# private, for-profit SMEs that took part in EU-funded projects, with the
# website and total EU contribution the file states.
CORDIS_HOST = "cordis.europa.eu"
CORDIS_URL = f"https://{CORDIS_HOST}/data/cordis-HORIZONprojects-csv.zip"


def cordis_pages(today: date) -> list[Page]:
    return [Page(url=CORDIS_URL)]


def _euros(value: str | None) -> float:
    try:
        return float(value or 0)
    except ValueError:
        return 0.0


def cordis_parse(body: bytes, today: date) -> ParsedPage:
    rows = csv_rows(read_zip_member(body, "organization.csv", "CORDIS"), ";")
    if rows and "organisationID" not in rows[0]:
        raise OpenSourceParseError("unexpected CORDIS columns")
    by_org: dict[str, dict] = {}
    for row in rows:
        if row.get("SME") != "true" or row.get("activityType") != "PRC":
            continue  # only private, for-profit SMEs
        org_id, name = text(row.get("organisationID")), text(row.get("name"))
        if not org_id or not name:
            continue
        org = by_org.setdefault(
            org_id,
            {"row": row, "projects": set(), "eu_contribution": 0.0},
        )
        org["projects"].add(row.get("projectAcronym") or row.get("projectID"))
        org["eu_contribution"] += _euros(row.get("ecContribution"))
    entries = [
        RegisterEntry(
            source=RegisterSource.EU_CORDIS,
            external_id=org_id,
            company_name=text(org["row"].get("name")),
            country=text(org["row"].get("country"))[:2],
            region=text(org["row"].get("city")) or None,
            industry_hint="EU Horizon Europe SME",
            raw_data={
                "projects": sorted(p for p in org["projects"] if p)[:20],
                "eu_contribution_eur": round(org["eu_contribution"], 2),
                "vat_number": org["row"].get("vatNumber") or None,
            },
            domain=site(org["row"].get("organizationURL")),
        )
        for org_id, org in by_org.items()
    ]
    return ParsedPage(entries, len(rows))


EU_CORDIS = OpenSource(
    source=RegisterSource.EU_CORDIS,
    host=CORDIS_HOST,
    licence="CC BY 4.0",
    pages=cordis_pages,
    parse=cordis_parse,
)

# ---------------------------------------------------------------- USAspending
# api.usaspending.gov, US public domain. Recent federal contracts in software
# and IT NAICS codes; one lead per recipient.
USASPENDING_HOST = "api.usaspending.gov"
USASPENDING_URL = f"https://{USASPENDING_HOST}/api/v2/search/spending_by_award/"
USASPENDING_NAICS = ("541511", "541512", "513210", "518210", "541715")
USASPENDING_LOOKBACK_DAYS = 14
USASPENDING_PAGE_SIZE = 100
USASPENDING_MAX_PAGES = 10


def usaspending_pages(today: date) -> list[Page]:
    start = (today - timedelta(days=USASPENDING_LOOKBACK_DAYS)).isoformat()
    return [
        Page(
            url=USASPENDING_URL,
            query="contracts",
            page_size=USASPENDING_PAGE_SIZE,
            json_body=json.dumps(
                {
                    "filters": {
                        "award_type_codes": ["A", "B", "C", "D"],
                        "time_period": [{"start_date": start, "end_date": today.isoformat()}],
                        "naics_codes": list(USASPENDING_NAICS),
                    },
                    "fields": [
                        "Recipient Name",
                        "Recipient UEI",
                        "Award Amount",
                        "Start Date",
                        "Award ID",
                    ],
                    "limit": USASPENDING_PAGE_SIZE,
                    "page": page,
                }
            ).encode(),
        )
        for page in range(1, USASPENDING_MAX_PAGES + 1)
    ]


def usaspending_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "USAspending")
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise OpenSourceParseError("unexpected USAspending body")
    by_recipient: dict[str, RegisterEntry] = {}
    for award in data["results"]:
        name = text((award or {}).get("Recipient Name"))
        if not name:
            continue
        key = text(award.get("Recipient UEI")) or name_key(name)
        if key in by_recipient:
            continue
        by_recipient[key] = RegisterEntry(
            source=RegisterSource.US_USASPENDING,
            external_id=key,
            company_name=name,
            country="US",
            industry_hint="US federal IT contract",
            raw_data={
                "award_id": award.get("Award ID"),
                "award_amount_usd": award.get("Award Amount"),
                "start_date": award.get("Start Date"),
            },
        )
    return ParsedPage(list(by_recipient.values()), len(data["results"]))


US_USASPENDING = OpenSource(
    source=RegisterSource.US_USASPENDING,
    host=USASPENDING_HOST,
    licence="US public domain",
    pages=usaspending_pages,
    parse=usaspending_parse,
)
