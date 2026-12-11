"""Regulator and procurement sources that are free and need no key:
ClinicalTrials.gov (industry sponsors of newly posted trials), openFDA 510(k)
clearances (medical-device makers) and EU TED (winners of IT contracts).
Pure: builds the requests and parses the bodies.

These name companies, not websites; every lead is keyed by its normalised
name, so the same company seen twice is one lead."""

from __future__ import annotations

import json
from datetime import date, timedelta
from urllib.parse import urlencode

from app.discovery.open_sources._common import dig, load_json, name_key, text
from app.domain.api_quota import QuotaRule
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource

# ---------------------------------------------------------------- ClinicalTrials.gov
# clinicaltrials.gov API v2, US public domain.
CT_HOST = "clinicaltrials.gov"
CT_URL = f"https://{CT_HOST}/api/v2/studies"
CT_LOOKBACK_DAYS = 7
CT_PAGE_SIZE = 1000  # the API maximum; a week of industry trials fits in one page


def ct_pages(today: date) -> list[Page]:
    since = (today - timedelta(days=CT_LOOKBACK_DAYS)).isoformat()
    return [
        Page(
            url=f"{CT_URL}?"
            + urlencode(
                {
                    "pageSize": CT_PAGE_SIZE,
                    "filter.advanced": (
                        "AREA[LeadSponsorClass]INDUSTRY AND "
                        f"AREA[StudyFirstPostDate]RANGE[{since},MAX]"
                    ),
                    "fields": "NCTId,LeadSponsorName,StudyFirstPostDate,LocationCountry,Condition",
                }
            )
        )
    ]


def ct_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "ClinicalTrials.gov")
    if not isinstance(data, dict) or not isinstance(data.get("studies"), list):
        raise OpenSourceParseError("unexpected ClinicalTrials.gov body")
    sponsors: dict[str, dict] = {}
    for study in data["studies"]:
        protocol = (study or {}).get("protocolSection") or {}
        name = text(dig(protocol, "sponsorCollaboratorsModule", "leadSponsor", "name"))
        if not name:
            continue
        sponsor = sponsors.setdefault(
            name_key(name), {"name": name, "trials": [], "countries": set()}
        )
        sponsor["trials"].append(dig(protocol, "identificationModule", "nctId"))
        for location in dig(protocol, "contactsLocationsModule", "locations") or []:
            if text((location or {}).get("country")):
                sponsor["countries"].add(text(location["country"]))
    entries = [
        RegisterEntry(
            source=RegisterSource.CLINICALTRIALS,
            external_id=key,
            company_name=s["name"],
            country="",  # the file names trial sites, not the sponsor's country
            industry_hint="clinical trial sponsor",
            raw_data={"trials": s["trials"][:20], "trial_countries": sorted(s["countries"])[:20]},
        )
        for key, s in sponsors.items()
    ]
    return ParsedPage(entries, len(data["studies"]))


CLINICALTRIALS = OpenSource(
    source=RegisterSource.CLINICALTRIALS,
    host=CT_HOST,
    licence="US public domain",
    pages=ct_pages,
    parse=ct_parse,
    # ClinicalTrials.gov asks for about 50 requests a minute at most.
    min_interval_seconds=1.3,
)

# ---------------------------------------------------------------- openFDA 510(k)
# api.fda.gov, CC0. Keyless use allows 1,000 requests a day; this uses one.
FDA_HOST = "api.fda.gov"
FDA_URL = f"https://{FDA_HOST}/device/510k.json"
FDA_LOOKBACK_DAYS = 14
FDA_PAGE_SIZE = 1000


def fda_pages(today: date) -> list[Page]:
    since = (today - timedelta(days=FDA_LOOKBACK_DAYS)).strftime("%Y%m%d")
    until = today.strftime("%Y%m%d")
    return [
        Page(
            url=f"{FDA_URL}?"
            + urlencode({"search": f"decision_date:[{since} TO {until}]", "limit": FDA_PAGE_SIZE})
        )
    ]


def fda_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "openFDA")
    if not isinstance(data, dict):
        raise OpenSourceParseError("unexpected openFDA body")
    if dig(data, "error", "code") == "NOT_FOUND":
        return ParsedPage([], 0)  # no clearances in the window
    if not isinstance(data.get("results"), list):
        raise OpenSourceParseError("unexpected openFDA body")
    applicants: dict[str, dict] = {}
    for clearance in data["results"]:
        name = text((clearance or {}).get("applicant"))
        if not name:
            continue
        applicant = applicants.setdefault(name_key(name), {"row": clearance, "clearances": []})
        applicant["clearances"].append(
            {
                "k_number": clearance.get("k_number"),
                "device": clearance.get("device_name"),
                "decided_on": clearance.get("decision_date"),
            }
        )
    entries = [
        RegisterEntry(
            source=RegisterSource.FDA_510K,
            external_id=key,
            company_name=text(a["row"].get("applicant")),
            country=text(a["row"].get("country_code"))[:2],
            region=text(a["row"].get("city")) or None,
            industry_hint="medical device (FDA 510(k))",
            raw_data={"clearances": a["clearances"][:20]},
        )
        for key, a in applicants.items()
    ]
    return ParsedPage(entries, len(data["results"]))


FDA_510K = OpenSource(
    source=RegisterSource.FDA_510K,
    host=FDA_HOST,
    licence="CC0 (openFDA)",
    pages=fda_pages,
    parse=fda_parse,
    # openFDA without a key: 1,000 requests a day per IP (kept 10% below).
    quotas=(QuotaRule(900, "day"),),
)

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
