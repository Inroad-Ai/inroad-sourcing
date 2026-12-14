"""Country job boards read for employer leads. Pure: builds requests, parses.

- jobboard-deutschland.de (Germany): plain HTML category pages, read directly.
  robots.txt blocks only /stellenanzeigen/ and /admin/; category pages are
  allowed. Only employer, city, category and a few job titles are kept (no job
  texts), so the board's listings are never mirrored.
- jobs.workinluxembourg.com (Luxembourg, run by ADEM): a JavaScript app, so
  its public offers page is rendered through Olostep (app/jobs/job_board_olostep.py);
  this module only parses the rendered text."""

from __future__ import annotations

import html
import re
from datetime import date
from urllib.parse import urlencode

from app.discovery.open_sources._common import name_key
from app.domain.api_quota import QuotaRule
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource

# ---------------------------------------------------------------- Germany
DE_HOST = "www.jobboard-deutschland.de"
DE_CATEGORIES = (
    "it",
    "ingenieurwesen",
    "finanzen-und-steuer",
    "marketing",
    "vertrieb",
    "personal",
    "verwaltung-und-recht",
    "logistik-und-transport",
    "handwerk-und-industrie",
    "gesundheit-und-medizin",
    "gastronomie",
)
DE_PAGES_PER_CATEGORY = 3  # the newest listings; 33 pages a run
DE_PAGE_SIZE = 10
# Each card's job link carries "<job> bei <employer> in <city>" in its title.
_DE_CARD = re.compile(
    r'href="https://www\.jobboard-deutschland\.de/job/(\d+)/[^"]*"[^>]*'
    r'title="([^"]+?) bei ([^"]+?)(?: in ([^"]+))?"'
)


def de_pages(today: date) -> list[Page]:
    return [
        Page(
            url=f"https://{DE_HOST}/jobs/{category}/?" + urlencode({"p": page}),
            query=category,
            page_size=DE_PAGE_SIZE,
        )
        for category in DE_CATEGORIES
        for page in range(1, DE_PAGES_PER_CATEGORY + 1)
    ]


def de_parse(body: bytes, today: date) -> ParsedPage:
    page = body.decode("utf-8", errors="replace")
    if "jobboard-deutschland" not in page:
        raise OpenSourceParseError("unexpected jobboard-deutschland page")
    category = re.search(r"/jobs/([a-z0-9-]+)/\?p=\d", page)
    cards = _DE_CARD.findall(page)
    employers: dict[str, dict] = {}
    for _job_id, title, employer, city in cards:
        employer, title = html.unescape(employer).strip(), html.unescape(title).strip()
        if not employer:
            continue
        lead = employers.setdefault(
            name_key(employer),
            {"name": employer, "city": html.unescape(city or "").strip(), "jobs": []},
        )
        if title not in lead["jobs"]:
            lead["jobs"].append(title)
    entries = [
        RegisterEntry(
            source=RegisterSource.JOBBOARD_DEUTSCHLAND,
            external_id=key,
            company_name=e["name"],
            country="DE",
            region=e["city"] or None,
            industry_hint=category.group(1) if category else None,
            raw_data={"jobs": e["jobs"][:10], "attribution": "jobboard-deutschland.de"},
        )
        for key, e in employers.items()
    ]
    return ParsedPage(entries, len(cards))


JOBBOARD_DEUTSCHLAND = OpenSource(
    source=RegisterSource.JOBBOARD_DEUTSCHLAND,
    host=DE_HOST,
    licence="public category pages (robots: /stellenanzeigen/ disallowed, not used)",
    pages=de_pages,
    parse=de_parse,
    min_interval_seconds=3.0,
    quotas=(QuotaRule(60, "day"),),
)

# ---------------------------------------------------------------- Luxembourg (Olostep)
LU_HOST = "jobs.workinluxembourg.com"
LU_PAGES = 10  # at most the newest 100 offers (10 per page) per run
_LU_META = re.compile(r"(?i)\b(?:posted|publi[ée]|ver[öo]ffentlicht)\b")
_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
# Olostep sometimes leaves raw HTML in the markdown (e.g. "<h5>title</h5>").
_HTML_TAG = re.compile(r"<[^>]+>")


def lu_offer_urls() -> list[str]:
    return [f"https://{LU_HOST}/offers?page={page}" for page in range(LU_PAGES)]


def _clean(line: str) -> str:
    line = _MD_LINK.sub(r"\1", line)
    return line.strip().lstrip("#*->_ ").rstrip("*_ ").strip()


def lu_offers(markdown: str) -> list[tuple[str, str, str, str]]:
    """(employer key, employer, job title, contract) per offer, newest first.
    Offers render as three lines: employer, job title, then "<contract> •
    Posted <when>"."""
    text = html.unescape(_HTML_TAG.sub("\n", markdown))
    lines = [c for c in (_clean(raw) for raw in text.splitlines()) if c]
    offers: list[tuple[str, str, str, str]] = []
    for i, line in enumerate(lines):
        if i < 2 or "•" not in line or not _LU_META.search(line):
            continue
        employer, title = lines[i - 2], lines[i - 1]
        if not employer or len(employer) > 150 or employer.isdigit():
            continue
        offers.append((name_key(employer), employer, title, line.split("•")[0].strip()))
    return offers


def lu_offer_fingerprint(offer: tuple[str, str, str, str]) -> str:
    """Stable id of one offer: employer key and job title."""
    return f"{offer[0]}|{offer[2].lower()}"


def lu_entries(offers: list[tuple[str, str, str, str]]) -> list[RegisterEntry]:
    """One lead per employer, with its newest job titles."""
    employers: dict[str, dict] = {}
    for key, employer, title, contract in offers:
        lead = employers.setdefault(key, {"name": employer, "jobs": []})
        lead["jobs"].append({"title": title, "contract": contract})
    return [
        RegisterEntry(
            source=RegisterSource.WORKINLUXEMBOURG_JOBS,
            external_id=key,
            company_name=e["name"],
            country="LU",
            industry_hint="hiring (Work in Luxembourg / ADEM)",
            raw_data={"jobs": e["jobs"][:10], "attribution": "jobs.workinluxembourg.com (ADEM)"},
        )
        for key, e in employers.items()
    ]


def lu_parse(markdown: str) -> list[RegisterEntry]:
    return lu_entries(lu_offers(markdown))
