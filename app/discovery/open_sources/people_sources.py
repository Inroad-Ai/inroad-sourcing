"""Founder and company sources from the "people and founders" part of the
sources review that are free and need no key: Wikidata founders and the
Remotive and Remote OK job feeds. Pure: builds requests, parses.

Founders are kept as name and role only (no email, phone or profile link):
personal contact data belongs to the people pipeline, which honours erasure
and suppression requests."""

from __future__ import annotations

import csv
import io
from datetime import date
from urllib.parse import urlencode

from app.discovery.open_sources._common import load_json, name_key, site, text
from app.domain.api_quota import QuotaRule
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource

# ---------------------------------------------------------------- Wikidata founders
# CC0, through the QLever public endpoint (the official one times out on this).
QLEVER_HOST = "qlever.dev"
QLEVER_URL = f"https://{QLEVER_HOST}/api/wikidata"
FOUNDED_WITHIN_YEARS = 8
# Not companies even when Wikidata files them under "business": educational
# institution, government agency, non-profit, party, religious org, sports
# club, museum, library.
_NOT_COMPANIES = (
    "wd:Q2385804 wd:Q327333 wd:Q163740 wd:Q7278 wd:Q1530022 wd:Q847017 wd:Q33506 wd:Q7075"
)


def wikidata_query(today: date) -> str:
    since = today.year - FOUNDED_WITHIN_YEARS
    return f"""PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT ?item (SAMPLE(?nm) AS ?name) (SAMPLE(?w) AS ?website) (MIN(YEAR(?d)) AS ?founded)
  (SAMPLE(?iso) AS ?country) (GROUP_CONCAT(DISTINCT ?fn; separator="|") AS ?founders)
  (SAMPLE(?cn) AS ?ceo)
WHERE {{
  ?item wdt:P31/wdt:P279* wd:Q4830453 .
  MINUS {{ VALUES ?no {{ {_NOT_COMPANIES} }} ?item wdt:P31/wdt:P279* ?no }}
  MINUS {{ ?item wdt:P576 ?dissolved }}
  ?item wdt:P112 ?f . ?f wdt:P31 wd:Q5 . ?f rdfs:label ?fn FILTER(LANG(?fn) = "en") .
  ?item wdt:P856 ?w . ?item wdt:P571 ?d FILTER(YEAR(?d) >= {since}) .
  ?item rdfs:label ?nm FILTER(LANG(?nm) = "en")
  OPTIONAL {{ ?item wdt:P17 ?c . ?c wdt:P297 ?iso }}
  OPTIONAL {{ ?item wdt:P169 ?ce . ?ce wdt:P31 wd:Q5 .
             ?ce rdfs:label ?cn FILTER(LANG(?cn) = "en") }}
}} GROUP BY ?item"""


def wikidata_pages(today: date) -> list[Page]:
    query = urlencode({"query": wikidata_query(today), "action": "csv_export"})
    return [Page(url=f"{QLEVER_URL}?{query}")]


def wikidata_parse(body: bytes, today: date) -> ParsedPage:
    content = body.decode("utf-8", errors="replace")
    rows = list(csv.DictReader(io.StringIO(content)))
    if rows and "founders" not in rows[0]:
        raise OpenSourceParseError("unexpected Wikidata founders columns")
    entries: list[RegisterEntry] = []
    for row in rows:
        qid = text(row.get("item")).rsplit("/", 1)[-1]
        name, domain = text(row.get("name")), site(row.get("website"))
        if not qid.startswith("Q") or not name or not domain:
            continue
        founders = [f for f in (text(x) for x in (row.get("founders") or "").split("|")) if f]
        entries.append(
            RegisterEntry(
                source=RegisterSource.WIKIDATA_FOUNDERS,
                external_id=qid,
                company_name=name,
                country=text(row.get("country"))[:2],
                industry_hint=None,
                raw_data={
                    "founders": [{"name": f, "role": "founder"} for f in founders[:10]],
                    "ceo": text(row.get("ceo")) or None,
                    "founded_year": text(row.get("founded")) or None,
                    "wikidata": f"https://www.wikidata.org/wiki/{qid}",
                },
                domain=domain,
            )
        )
    return ParsedPage(entries, len(rows))


WIKIDATA_FOUNDERS = OpenSource(
    source=RegisterSource.WIKIDATA_FOUNDERS,
    host=QLEVER_HOST,
    licence="CC0 1.0 (Wikidata)",
    pages=wikidata_pages,
    parse=wikidata_parse,
)

# ---------------------------------------------------------------- Remotive
# remotive.com public API. Its terms: at most ~4 requests a day, link back and
# name Remotive as the source, never display its jobs to collect signups.
# Used only as internal company leads; the job URL is kept for attribution.
REMOTIVE_HOST = "remotive.com"
REMOTIVE_URL = f"https://{REMOTIVE_HOST}/api/remote-jobs"


def remotive_pages(today: date) -> list[Page]:
    return [Page(url=REMOTIVE_URL)]


def remotive_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "Remotive")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise OpenSourceParseError("unexpected Remotive body")
    companies: dict[str, dict] = {}
    for job in data["jobs"]:
        name = text((job or {}).get("company_name"))
        if not name:
            continue
        company = companies.setdefault(name_key(name), {"name": name, "jobs": []})
        company["jobs"].append(
            {
                "title": text(job.get("title")),
                "category": job.get("category"),
                "location": job.get("candidate_required_location"),
                "url": job.get("url"),
            }
        )
    entries = [
        RegisterEntry(
            source=RegisterSource.REMOTIVE_JOBS,
            external_id=key,
            company_name=c["name"],
            country="",
            industry_hint="hiring remotely (Remotive)",
            raw_data={"jobs": c["jobs"][:10], "attribution": "Remotive (remotive.com)"},
        )
        for key, c in companies.items()
    ]
    return ParsedPage(entries, len(data["jobs"]))


REMOTIVE_JOBS = OpenSource(
    source=RegisterSource.REMOTIVE_JOBS,
    host=REMOTIVE_HOST,
    licence="Remotive API terms (link back, max ~4 requests/day)",
    pages=remotive_pages,
    parse=remotive_parse,
    quotas=(QuotaRule(4, "day"),),
)

# ---------------------------------------------------------------- Remote OK
# remoteok.com/api: terms ask to link back to the job URL and name Remote OK
# as the source. Internal company leads only; the job URL is kept.
REMOTEOK_HOST = "remoteok.com"
REMOTEOK_URL = f"https://{REMOTEOK_HOST}/api"


def remoteok_pages(today: date) -> list[Page]:
    return [Page(url=REMOTEOK_URL)]


def remoteok_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "Remote OK")
    if not isinstance(data, list):
        raise OpenSourceParseError("unexpected Remote OK body")
    jobs = [
        j for j in data if isinstance(j, dict) and "position" in j
    ]  # item 0 is the legal notice
    companies: dict[str, dict] = {}
    for job in jobs:
        name = text(job.get("company"))
        if not name:
            continue
        company = companies.setdefault(name_key(name), {"name": name, "jobs": []})
        company["jobs"].append(
            {
                "title": text(job.get("position")),
                "tags": (job.get("tags") or [])[:6],
                "location": job.get("location"),
                "url": job.get("url"),
            }
        )
    entries = [
        RegisterEntry(
            source=RegisterSource.REMOTEOK_JOBS,
            external_id=key,
            company_name=c["name"],
            country="",
            industry_hint="hiring remotely (Remote OK)",
            raw_data={"jobs": c["jobs"][:10], "attribution": "Remote OK (remoteok.com)"},
        )
        for key, c in companies.items()
    ]
    return ParsedPage(entries, len(jobs))


REMOTEOK_JOBS = OpenSource(
    source=RegisterSource.REMOTEOK_JOBS,
    host=REMOTEOK_HOST,
    licence="Remote OK API terms (link back, name Remote OK)",
    pages=remoteok_pages,
    parse=remoteok_parse,
    quotas=(QuotaRule(24, "day"),),
)
