"""National company registers that are free and need no key: Norway
(Bronnoysund), Finland (PRH), Czech Republic (ARES) and Estonia (e-Business
Register). Pure: builds the requests and parses the bodies.

Each keeps only active companies, in software/IT activity codes where the
register has them, or with a tech-looking name where it does not."""

from __future__ import annotations

import json
from datetime import date, timedelta
from urllib.parse import urlencode

from app.discovery.open_sources._common import (
    dig,
    load_json,
    parse_day,
    site,
    text,
    within,
    zip_csv,
)
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource, looks_like_tech

# ---------------------------------------------------------------- Norway
# data.brreg.no, Norwegian Licence for Open Government Data (NLOD). The only
# register that also publishes a company's website.
BRREG_HOST = "data.brreg.no"
BRREG_URL = f"https://{BRREG_HOST}/enhetsregisteret/api/enheter"
# NACE prefixes: computer programming/consulting, software publishing, data
# processing and hosting.
BRREG_CODES = ("62", "58.29", "63.1")
BRREG_LOOKBACK_DAYS = 14
BRREG_PAGE_SIZE = 100
BRREG_MAX_PAGES = 5


def brreg_pages(today: date) -> list[Page]:
    since = (today - timedelta(days=BRREG_LOOKBACK_DAYS)).isoformat()
    return [
        Page(
            url=f"{BRREG_URL}?"
            + urlencode(
                {
                    "naeringskode": code,
                    "fraRegistreringsdatoEnhetsregisteret": since,
                    "size": BRREG_PAGE_SIZE,
                    "page": page,
                }
            ),
            query=code,
            page_size=BRREG_PAGE_SIZE,
        )
        for code in BRREG_CODES
        for page in range(BRREG_MAX_PAGES)
    ]


def brreg_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "Brreg")
    if not isinstance(data, dict) or "page" not in data:
        raise OpenSourceParseError("unexpected Brreg body")
    units = dig(data, "_embedded", "enheter") or []
    entries: list[RegisterEntry] = []
    for unit in units:
        if not isinstance(unit, dict) or unit.get("konkurs") or unit.get("underAvvikling"):
            continue
        number, name = text(unit.get("organisasjonsnummer")), text(unit.get("navn"))
        if not number or not name:
            continue
        code = dig(unit, "naeringskode1", "kode")
        entries.append(
            RegisterEntry(
                source=RegisterSource.NORWAY_BRREG,
                external_id=number,
                company_name=name,
                country="NO",
                region=text(dig(unit, "forretningsadresse", "kommune")) or None,
                industry_hint=" ".join(
                    p for p in (text(code), text(dig(unit, "naeringskode1", "beskrivelse"))) if p
                )
                or None,
                raw_data={
                    "registered_on": unit.get("registreringsdatoEnhetsregisteret"),
                    "founded_on": unit.get("stiftelsesdato"),
                    "form": dig(unit, "organisasjonsform", "kode"),
                },
                domain=site(unit.get("hjemmeside")),
            )
        )
    return ParsedPage(entries, len(units))


NORWAY_BRREG = OpenSource(
    source=RegisterSource.NORWAY_BRREG,
    host=BRREG_HOST,
    licence="NLOD 2.0",
    pages=brreg_pages,
    parse=brreg_parse,
)

# ---------------------------------------------------------------- Finland
# avoindata.prh.fi YTJ open data API v3, CC BY 4.0.
PRH_HOST = "avoindata.prh.fi"
PRH_URL = f"https://{PRH_HOST}/opendata-ytj-api/v3/companies"
PRH_CODES = ("62", "5829", "631")
PRH_LOOKBACK_DAYS = 14
PRH_PAGE_SIZE = 100
PRH_MAX_PAGES = 5


def prh_pages(today: date) -> list[Page]:
    since = (today - timedelta(days=PRH_LOOKBACK_DAYS)).isoformat()
    return [
        Page(
            url=f"{PRH_URL}?"
            + urlencode({"mainBusinessLine": code, "registrationDateStart": since, "page": page}),
            query=code,
            page_size=PRH_PAGE_SIZE,
        )
        for code in PRH_CODES
        for page in range(1, PRH_MAX_PAGES + 1)
    ]


def _prh_name(company: dict) -> str:
    names = [n for n in company.get("names") or [] if isinstance(n, dict)]
    current = [n for n in names if not n.get("endDate")] or names
    return text(current[0].get("name")) if current else ""


def _prh_city(company: dict) -> str | None:
    for address in company.get("addresses") or []:
        for office in (address or {}).get("postOffices") or []:
            city = text((office or {}).get("city"))
            if city:
                return city
    return None


def prh_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "PRH")
    if not isinstance(data, dict) or "companies" not in data:
        raise OpenSourceParseError("unexpected PRH body")
    companies = data.get("companies") or []
    entries: list[RegisterEntry] = []
    for company in companies:
        if not isinstance(company, dict) or company.get("companySituations"):
            continue  # bankruptcy, liquidation or restructuring
        business_id, name = text(dig(company, "businessId", "value")), _prh_name(company)
        if not business_id or not name:
            continue
        website = company.get("website")
        entries.append(
            RegisterEntry(
                source=RegisterSource.FINLAND_PRH,
                external_id=business_id,
                company_name=name,
                country="FI",
                region=_prh_city(company),
                industry_hint=text(dig(company, "mainBusinessLine", "type")) or None,
                raw_data={"registered_on": dig(company, "businessId", "registrationDate")},
                domain=site(website.get("url") if isinstance(website, dict) else website),
            )
        )
    return ParsedPage(entries, len(companies))


FINLAND_PRH = OpenSource(
    source=RegisterSource.FINLAND_PRH,
    host=PRH_HOST,
    licence="CC BY 4.0",
    pages=prh_pages,
    parse=prh_parse,
)

# ---------------------------------------------------------------- Czech Republic
# ares.gov.cz public REST API (open data). The search takes a name, not an
# activity code, so it searches a few tech words, like the Ireland intake.
ARES_HOST = "ares.gov.cz"
ARES_URL = f"https://{ARES_HOST}/ekonomicke-subjekty-v-be/rest/ekonomicke-subjekty/vyhledat"
# ARES refuses a search with more than 1,000 matches, so each word must stay
# narrower than that ("technologies" alone matched 1,095 in Dec 2026).
ARES_WORDS = ("software", "digital", "cloud", "data", "robotics", "cyber")
ARES_PAGE_SIZE = 100
ARES_MAX_PAGES = 5


def ares_pages(today: date) -> list[Page]:
    return [
        Page(
            url=ARES_URL,
            query=word,
            page_size=ARES_PAGE_SIZE,
            json_body=json.dumps(
                {"obchodniJmeno": word, "pocet": ARES_PAGE_SIZE, "start": page * ARES_PAGE_SIZE}
            ).encode(),
        )
        for word in ARES_WORDS
        for page in range(ARES_MAX_PAGES)
    ]


def ares_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "ARES")
    if not isinstance(data, dict) or "ekonomickeSubjekty" not in data:
        raise OpenSourceParseError("unexpected ARES body")
    subjects = data.get("ekonomickeSubjekty") or []
    entries: list[RegisterEntry] = []
    for subject in subjects:
        if not isinstance(subject, dict) or subject.get("datumZaniku"):
            continue  # dissolved
        if text(dig(subject, "sidlo", "kodStatu")) != "CZ":
            continue  # foreign entities with a Czech registration
        ico = text(subject.get("ico")) or text(subject.get("icoId")).removeprefix("ARES_")
        name = text(subject.get("obchodniJmeno"))
        if not ico or not name:
            continue
        entries.append(
            RegisterEntry(
                source=RegisterSource.CZECH_ARES,
                external_id=ico,
                company_name=name,
                country="CZ",
                region=text(dig(subject, "sidlo", "nazevObce")) or None,
                industry_hint=", ".join(subject.get("czNace") or []) or None,
                raw_data={"founded_on": subject.get("datumVzniku")},
            )
        )
    return ParsedPage(entries, len(subjects))


CZECH_ARES = OpenSource(
    source=RegisterSource.CZECH_ARES,
    host=ARES_HOST,
    licence="Czech open data (ARES)",
    pages=ares_pages,
    parse=ares_parse,
)

# ---------------------------------------------------------------- Estonia
# avaandmed.ariregister.rik.ee daily bulk file (~19 MB zip, CC BY 4.0). It has
# no activity code, so only recent registrations with a tech-looking name are kept.
ARIREGISTER_HOST = "avaandmed.ariregister.rik.ee"
ARIREGISTER_URL = (
    f"https://{ARIREGISTER_HOST}/sites/default/files/avaandmed/"
    "ettevotja_rekvisiidid__lihtandmed.csv.zip"
)
ARIREGISTER_LOOKBACK_DAYS = 365
ARIREGISTER_REGISTERED = "R"


def ariregister_pages(today: date) -> list[Page]:
    return [Page(url=ARIREGISTER_URL)]


def ariregister_parse(body: bytes, today: date) -> ParsedPage:
    entries: list[RegisterEntry] = []
    total = 0
    with zip_csv(body, ".csv", "Estonian register", ";", frozenset({"ariregistri_kood"})) as rows:
        for row in rows:
            total += 1
            name, code = text(row.get("nimi")), text(row.get("ariregistri_kood"))
            if not name or not code or row.get("ettevotja_staatus") != ARIREGISTER_REGISTERED:
                continue
            first_entry = parse_day(row.get("ettevotja_esmakande_kpv"))
            if not within(first_entry, today, ARIREGISTER_LOOKBACK_DAYS) or not looks_like_tech(
                name
            ):
                continue
            entries.append(
                RegisterEntry(
                    source=RegisterSource.ESTONIA_ARIREGISTER,
                    external_id=code,
                    company_name=name,
                    country="EE",
                    region=text(row.get("asukoha_ehak_tekstina")) or None,
                    raw_data={
                        "registered_on": first_entry.isoformat() if first_entry else None,
                        "form": row.get("ettevotja_oiguslik_vorm"),
                        "link": row.get("teabesysteemi_link"),
                    },
                )
            )
    return ParsedPage(entries, total)


ESTONIA_ARIREGISTER = OpenSource(
    source=RegisterSource.ESTONIA_ARIREGISTER,
    host=ARIREGISTER_HOST,
    licence="CC BY 4.0",
    pages=ariregister_pages,
    parse=ariregister_parse,
)
