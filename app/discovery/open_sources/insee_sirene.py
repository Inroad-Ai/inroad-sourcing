"""France: new companies from INSEE's official SIRENE API (api.insee.fr,
api-sirene 3.11, Licence Ouverte 2.0). Needs a free key, sent by the job as
the X-INSEE-Api-Key-Integration header; the key is never part of a URL.
Pure: builds the requests and parses the bodies.

Replaces the Opendatasoft mirror for France: INSEE is the publisher, and its
API is meant for programmatic use (no robots.txt question). Keyless quota is
not offered; a key allows 30 requests a minute, and a weekly run makes two."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

from app.discovery.open_sources._common import load_json, text
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource

INSEE_HOST = "api.insee.fr"
INSEE_URL = f"https://{INSEE_HOST}/api-sirene/3.11/siren"
KEY_HEADER = "X-INSEE-Api-Key-Integration"
# Computer programming, IT consulting, software publishing, data processing.
INSEE_NAF_CODES = ("62.01Z", "62.02A", "58.29C", "63.11Z")
INSEE_LOOKBACK_DAYS = 14
INSEE_PAGE_SIZE = 1000  # the API maximum
INSEE_MAX_PAGES = 2  # offset paging is limited; two weeks of new IT firms fit
SOLE_TRADER = "1000"  # categorieJuridique of an individual entrepreneur: a person
NOT_DISCLOSED = "[ND]"


def insee_query(today: date) -> str:
    since = (today - timedelta(days=INSEE_LOOKBACK_DAYS)).isoformat()
    codes = " OR ".join(f"activitePrincipaleUniteLegale:{code}" for code in INSEE_NAF_CODES)
    return (
        f"dateCreationUniteLegale:[{since} TO {today.isoformat()}] AND "
        f"statutDiffusionUniteLegale:O AND periode(({codes}) AND etatAdministratifUniteLegale:A)"
    )


def insee_pages(today: date) -> list[Page]:
    query = insee_query(today)
    return [
        Page(
            url=f"{INSEE_URL}?"
            + urlencode({"q": query, "nombre": INSEE_PAGE_SIZE, "debut": page * INSEE_PAGE_SIZE}),
            query="new-it-companies",
            page_size=INSEE_PAGE_SIZE,
        )
        for page in range(INSEE_MAX_PAGES)
    ]


def _value(unit: dict[str, Any], period: dict[str, Any], key: str) -> str:
    """A field may sit on the unit or on its current period; [ND] means hidden."""
    value = text(period.get(key)) or text(unit.get(key))
    return "" if value == NOT_DISCLOSED else value


def insee_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "INSEE SIRENE")
    if not isinstance(data, dict):
        raise OpenSourceParseError("unexpected INSEE SIRENE body")
    if (data.get("header") or {}).get("statut") == 404:
        return ParsedPage([], 0)  # INSEE answers 404 when nothing matches
    units = data.get("unitesLegales")
    if not isinstance(units, list):
        raise OpenSourceParseError("unexpected INSEE SIRENE body")
    entries: list[RegisterEntry] = []
    for unit in units:
        if not isinstance(unit, dict):
            continue
        periods = unit.get("periodesUniteLegale") or [{}]
        current = periods[0] if isinstance(periods[0], dict) else {}
        if _value(unit, current, "categorieJuridiqueUniteLegale") == SOLE_TRADER:
            continue  # an individual, not a company
        name = _value(unit, current, "denominationUniteLegale")
        siren = text(unit.get("siren"))
        if not name or not siren:
            continue
        entries.append(
            RegisterEntry(
                source=RegisterSource.FRANCE_SIRENE,
                external_id=siren,
                company_name=name,
                country="FR",
                industry_hint=_value(unit, current, "activitePrincipaleUniteLegale") or None,
                raw_data={
                    "created_on": unit.get("dateCreationUniteLegale"),
                    "legal_category": _value(unit, current, "categorieJuridiqueUniteLegale")
                    or None,
                    "headcount_band": _value(unit, current, "trancheEffectifsUniteLegale") or None,
                },
            )
        )
    return ParsedPage(entries, len(units))


FRANCE_INSEE = OpenSource(
    source=RegisterSource.FRANCE_SIRENE,
    host=INSEE_HOST,
    licence="Licence Ouverte 2.0 (INSEE)",
    pages=insee_pages,
    parse=insee_parse,
    # INSEE allows 30 requests a minute per key.
    min_interval_seconds=2.2,
)
