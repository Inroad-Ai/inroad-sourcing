"""Public R&D grant sources that are free and need no key: NIH RePORTER
(SBIR/STTR small-business awards), the SBIR.gov award file and UKRI Gateway
to Research (Innovate UK grants). A grant is a funding signal; only
company recipients are kept, never universities or public bodies. Pure:
builds the requests and parses the bodies.

None of them keeps the personal contact details these sources publish
(principal investigators, their emails and phones): leads carry company
facts only."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from app.discovery.open_sources._common import (
    dig,
    load_json,
    name_key,
    text,
)
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry

NIH_REPORTER = "nih_reporter"
INNOVATE_UK = "innovate_uk"


def _amount(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------- NIH RePORTER
# api.reporter.nih.gov/v2/projects/search (POST, no key; US public domain).
# SBIR (R43/R44) and STTR (R41/R42) awards by award-notice date, for-profit
# organisations only. The API asks for at most one request a second and big
# jobs outside US working hours. It answers HTTP 500 now and then for a valid
# body; the run counts that page as failed and the next run tries again.
NIH_HOST = "api.reporter.nih.gov"
NIH_URL = f"https://{NIH_HOST}/v2/projects/search"
NIH_ACTIVITY_CODES = ("R41", "R42", "R43", "R44")
NIH_LOOKBACK_DAYS = 90
NIH_PAGE_SIZE = 500  # the API's maximum
NIH_MAX_PAGES = 4
NIH_FIELDS = (
    "ApplId",
    "ProjectNum",
    "ProjectTitle",
    "ActivityCode",
    "FiscalYear",
    "AwardAmount",
    "AwardNoticeDate",
    "Organization",
    "OrganizationType",
    "AgencyIcAdmin",
)


def nih_pages(today: date) -> list[Page]:
    start = (today - timedelta(days=NIH_LOOKBACK_DAYS)).isoformat()
    return [
        Page(
            url=NIH_URL,
            query="small_business",
            page_size=NIH_PAGE_SIZE,
            json_body=json.dumps(
                {
                    "criteria": {
                        "activity_codes": list(NIH_ACTIVITY_CODES),
                        "award_notice_date": {"from_date": start, "to_date": today.isoformat()},
                    },
                    "include_fields": list(NIH_FIELDS),
                    "offset": page * NIH_PAGE_SIZE,
                    "limit": NIH_PAGE_SIZE,
                    "sort_field": "award_notice_date",
                    "sort_order": "desc",
                }
            ).encode(),
        )
        for page in range(NIH_MAX_PAGES)
    ]


def nih_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "NIH RePORTER")
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise OpenSourceParseError("unexpected NIH RePORTER body")
    by_org: dict[str, RegisterEntry] = {}
    for project in data["results"]:
        if not isinstance(project, dict):
            continue
        if dig(project, "organization_type", "code") != "FP":
            continue  # for-profit only: SBIR/STTR go to small businesses
        org = project.get("organization") or {}
        name = text(org.get("org_name"))
        if not name:
            continue
        key = text(org.get("primary_uei")) or name_key(name)
        if key in by_org:
            by_org[key].raw_data["award_count"] += 1  # newest award first
            continue
        by_org[key] = RegisterEntry(
            source=NIH_REPORTER,
            external_id=key,
            company_name=name,
            country=text(org.get("org_fips"))[:2] or "US",
            region=text(org.get("org_state")) or None,
            industry_hint="NIH SBIR/STTR award",
            raw_data={
                "project_num": project.get("project_num"),
                "project_title": text(project.get("project_title")) or None,
                "activity_code": project.get("activity_code"),
                "award_amount_usd": project.get("award_amount"),
                "award_notice_date": text(project.get("award_notice_date"))[:10] or None,
                "institute": dig(project, "agency_ic_admin", "abbreviation"),
                "city": text(org.get("org_city")) or None,
                "award_count": 1,
            },
        )
    return ParsedPage(list(by_org.values()), len(data["results"]))


NIH_SMALL_BUSINESS = OpenSource(
    source=NIH_REPORTER,
    host=NIH_HOST,
    licence="US public domain (NIH RePORTER)",
    pages=nih_pages,
    parse=nih_parse,
    # NIH RePORTER asks for at most one request a second.
    min_interval_seconds=1.1,
)

# ---------------------------------------------------------------- Innovate UK
# UKRI Gateway to Research (gtr.ukri.org/gtr/api, Open Government Licence
# v3.0). Projects whose lead funder is Innovate UK, newest start first; each
# project lists its participants with the grant offered to each. GtR gives no
# Companies House number or website, and the `.json` suffix stands in for
# the vnd.rcuk.gtr.json Accept header. A participant is kept only when its
# name carries a company form (Ltd, plc, LLP, Cyf, Inc, GmbH...) and no
# academic or public-body word: GtR lists universities, NHS bodies, councils,
# Catapults, farming partnerships and individual farmers as participants too.
GTR_HOST = "gtr.ukri.org"
GTR_URL = f"https://{GTR_HOST}/gtr/api/projects.json"
GTR_PAGE_SIZE = 100  # the API allows 10-100
GTR_MAX_PAGES = 10
# GtR publishes in batches, with start dates months behind; a year back
# covers about 1,000 projects.
GTR_LOOKBACK_DAYS = 365
_UK_COMPANY_FORMS = frozenset({"ltd", "limited", "plc", "llp", "cyf", "cyfyngedig"})
_COMPANY_FORMS = _UK_COMPANY_FORMS | frozenset(
    {
        "inc",
        "llc",
        "corp",
        "corporation",
        "gmbh",
        "ag",
        "bv",
        "nv",
        "sa",
        "sas",
        "sarl",
        "srl",
        "spa",
        "ab",
        "aps",
        "oy",
        "pty",
    }
)
_NOT_COMPANY_WORDS = frozenset(
    {
        "university",
        "universities",
        "college",
        "school",
        "academy",
        "nhs",
        "hospital",
        "hospitals",
        "council",
        "catapult",
        "trust",
        "institute",
        "government",
        "ministry",
        "department",
        "authority",
        "association",
        "cic",
    }
)


def gtr_pages(today: date) -> list[Page]:
    return [
        Page(
            url=f"{GTR_URL}?"
            + urlencode(
                {
                    "q": "Innovate UK",
                    "f": "pro.lf",
                    "sf": "pro.sd",
                    "so": "D",
                    "s": GTR_PAGE_SIZE,
                    "p": page,
                }
            ),
            query="innovate_uk",
            page_size=GTR_PAGE_SIZE,
        )
        for page in range(1, GTR_MAX_PAGES + 1)
    ]


def _name_words(name: str) -> set[str]:
    return {w.strip(".,&()'\"").lower() for w in name.replace("-", " ").split()}


def _is_company(name: str) -> bool:
    words = _name_words(name)
    return bool(words & _COMPANY_FORMS) and not words & _NOT_COMPANY_WORDS


def _fund_start(project: dict[str, Any]) -> date | None:
    for link in dig(project, "links", "link") or []:
        if isinstance(link, dict) and link.get("rel") == "FUND" and link.get("start"):
            try:
                # Epoch ms of UK midnight (23:00 or 00:00 UTC); +12 h lands on
                # the right calendar day either way.
                return datetime.fromtimestamp(int(link["start"]) / 1000 + 43200, tz=UTC).date()
            except (TypeError, ValueError, OverflowError, OSError):
                return None
    return None


def gtr_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "Gateway to Research")
    if not isinstance(data, dict) or not isinstance(data.get("project"), list):
        raise OpenSourceParseError("unexpected Gateway to Research body")
    since = today - timedelta(days=GTR_LOOKBACK_DAYS)
    by_org: dict[str, RegisterEntry] = {}
    for project in data["project"]:
        if not isinstance(project, dict) or project.get("leadFunder") != "Innovate UK":
            continue
        start = _fund_start(project)
        if start is None or start < since:
            continue  # starts after today are kept: grants are offered ahead
        reference = next(
            (
                text(i.get("value"))
                for i in dig(project, "identifiers", "identifier") or []
                if isinstance(i, dict)
            ),
            None,
        )
        for participant in dig(project, "participantValues", "participant") or []:
            if not isinstance(participant, dict):
                continue
            org_id = text(participant.get("organisationId"))
            name = text(participant.get("organisationName"))
            if not org_id or not name or not _is_company(name):
                continue
            grant = _amount(participant.get("grantOffer"))
            if org_id in by_org:
                known = by_org[org_id].raw_data
                known["project_count"] += 1
                known["grant_offer_gbp"] = round(known["grant_offer_gbp"] + grant, 2)
                continue
            by_org[org_id] = RegisterEntry(
                source=INNOVATE_UK,
                external_id=org_id,
                company_name=name,
                # A foreign form (BV, GmbH...) is a non-UK partner; GtR's
                # participant list carries no address.
                country="GB" if _name_words(name) & _UK_COMPANY_FORMS else "",
                industry_hint=f"Innovate UK {text(project.get('grantCategory')) or 'grant'}",
                raw_data={
                    "project_ref": reference,
                    "project_title": text(project.get("title")) or None,
                    "grant_category": text(project.get("grantCategory")) or None,
                    "role": participant.get("role"),
                    "start_date": start.isoformat(),
                    "grant_offer_gbp": round(grant, 2),
                    "project_cost_gbp": _amount(participant.get("projectCost")),
                    "project_count": 1,
                },
            )
    return ParsedPage(list(by_org.values()), len(data["project"]))


INNOVATE_UK_GRANTS = OpenSource(
    source=INNOVATE_UK,
    host=GTR_HOST,
    licence="Open Government Licence v3.0 (UKRI Gateway to Research)",
    pages=gtr_pages,
    parse=gtr_parse,
)
