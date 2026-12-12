"""Two more free, keyless lead sources. Pure: builds the requests and parses
the bodies.

- EIC Accelerator: the companies the European Innovation Council funded,
  read from the CORDIS Horizon Europe bulk CSV (CC BY 4.0), where each EIC
  Accelerator grant is a project with funding scheme HORIZON-EIC-ACC or
  HORIZON-EIC-ACC-BF (blended finance). The EIC's own lists are PDFs and its
  Data Hub has no download or API, so CORDIS is the machine-readable copy.
- ATS board list: the per-ATS company lists of the open ats-scrapers project
  (github.com/kalil0321/ats-scrapers, code MIT, dataset CC0), here only the
  Greenhouse, Lever and Ashby boards. A board token is not a website, so these
  leads carry the board in raw_data and no domain.

Checked and not built (Dec 2026): CertStream (the public server streams
nothing), USPTO trademarks (every bulk/API route now needs a key), EPO Deep
Tech Finder (Dealroom-derived data, no API, no reuse terms)."""

from __future__ import annotations

import re
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from app.discovery.open_sources._common import (
    csv_body,
    site,
    text,
    zip_csv,
)
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry

EIC_ACCELERATOR_SOURCE = "eic_accelerator"
ATS_BOARD_LIST_SOURCE = "ats_board_list"

# ---------------------------------------------------------------- EIC Accelerator
# The same ~38 MB zip as the eu_cordis source; this one joins project.csv
# (to find the EIC Accelerator grants) with organization.csv (the company).
EIC_HOST = "cordis.europa.eu"
EIC_URL = f"https://{EIC_HOST}/data/cordis-HORIZONprojects-csv.zip"
EIC_SCHEME_PREFIX = "HORIZON-EIC-ACC"  # HORIZON-EIC-ACC and HORIZON-EIC-ACC-BF


def eic_pages(today: date) -> list[Page]:
    return [Page(url=EIC_URL)]


def _euros(value: str | None) -> float:
    try:
        return float(value or 0)
    except ValueError:
        return 0.0


def eic_parse(body: bytes, today: date) -> ParsedPage:
    with zip_csv(
        body, "project.csv", "CORDIS", ";", frozenset({"id", "fundingScheme"})
    ) as projects:
        grants = {
            p["id"]: p
            for p in projects
            if text(p.get("fundingScheme")).startswith(EIC_SCHEME_PREFIX) and p.get("id")
        }
    by_org: dict[str, dict[str, Any]] = {}
    with zip_csv(
        body,
        "organization.csv",
        "CORDIS",
        ";",
        frozenset({"projectID", "organisationID", "role"}),
    ) as orgs:
        for row in orgs:
            project = grants.get(text(row.get("projectID")))
            # An EIC Accelerator grant has one beneficiary, the coordinator; the
            # rest are affiliated third parties.
            if project is None or row.get("role") != "coordinator":
                continue
            org_id, name = text(row.get("organisationID")), text(row.get("name"))
            if not org_id or not name:
                continue
            org = by_org.setdefault(org_id, {"row": row, "grants": []})
            scheme = text(project.get("fundingScheme"))
            org["grants"].append(
                {
                    "project_id": project.get("id"),
                    "acronym": project.get("acronym"),
                    "call": project.get("masterCall"),
                    "blended_finance": scheme.endswith("-BF"),
                    "eu_grant_eur": _euros(row.get("ecContribution")),
                    "status": project.get("status"),
                    "signed": project.get("ecSignatureDate") or None,
                    "start": project.get("startDate") or None,
                }
            )
    entries = []
    for org_id, org in by_org.items():
        row = org["row"]
        entries.append(
            RegisterEntry(
                source=EIC_ACCELERATOR_SOURCE,
                external_id=org_id,
                company_name=text(row.get("name")),
                country=text(row.get("country"))[:2],
                region=text(row.get("city")) or None,
                industry_hint="EIC Accelerator",
                raw_data={
                    "vat_number": text(row.get("vatNumber")) or None,
                    "sme": row.get("SME") == "true",
                    "grants": org["grants"],
                },
                domain=site(row.get("organizationURL")),
            )
        )
    return ParsedPage(entries, len(grants))


EIC_ACCELERATOR = OpenSource(
    source=EIC_ACCELERATOR_SOURCE,
    host=EIC_HOST,
    licence="CC BY 4.0 (CORDIS)",
    pages=eic_pages,
    parse=eic_parse,
)

# ---------------------------------------------------------------- ATS board list
# One CSV per ATS, `name,slug,url` (a few older files are `name,url`, where
# url is the bare slug; those carry no provider and are skipped here).
ATS_HOST = "raw.githubusercontent.com"
ATS_URL = f"https://{ATS_HOST}/kalil0321/ats-scrapers/main/ats-companies/{{ats}}.csv"
# Board URL host -> (provider, canonical board URL). Providers match
# app.domain.job_board.JobProvider.
_ATS_BOARDS = {
    "greenhouse.io": ("greenhouse", "https://job-boards.greenhouse.io/{}"),
    "lever.co": ("lever", "https://jobs.lever.co/{}"),
    "ashbyhq.com": ("ashby", "https://jobs.ashbyhq.com/{}"),
}
ATS_FILES = ("greenhouse", "lever", "ashby")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def ats_pages(today: date) -> list[Page]:
    return [Page(url=ATS_URL.format(ats=ats)) for ats in ATS_FILES]


def _board(url: str) -> tuple[str, str] | None:
    """(provider, first path segment) of a Greenhouse/Lever/Ashby board link."""
    parts = urlsplit(url if "://" in url else "https://" + url)
    host = (parts.hostname or "").lower()
    for suffix, (provider, _) in _ATS_BOARDS.items():
        if host == suffix or host.endswith("." + suffix):
            segment = parts.path.strip("/").split("/")[0]
            return (provider, segment) if segment else None
    return None


def _name_from_token(token: str) -> str:
    return " ".join(w.capitalize() for w in re.split(r"[-_.]+", token) if w)


def ats_parse(body: bytes, today: date) -> ParsedPage:
    boards: dict[str, RegisterEntry] = {}
    total = 0
    with csv_body(body, ",", "ATS list", frozenset({"name", "url"})) as rows:
        for row in rows:
            total += 1
            board = _board(text(row.get("url")))
            if board is None:
                continue
            provider, token = board
            token = text(row.get("slug")) or token
            if not _TOKEN.match(token):
                continue
            key = f"{provider}:{token.lower()}"
            if key in boards:
                continue
            template = next(t for p, t in _ATS_BOARDS.values() if p == provider)
            boards[key] = RegisterEntry(
                source=ATS_BOARD_LIST_SOURCE,
                external_id=key,
                company_name=text(row.get("name")) or _name_from_token(token),
                country="",
                industry_hint=f"{provider} job board",
                raw_data={
                    "ats": provider,
                    "board_token": token,
                    "board_url": template.format(token),
                },
            )
    if total == 0 and body.strip():
        raise OpenSourceParseError("unexpected ATS list body")
    return ParsedPage(list(boards.values()), total)


ATS_BOARD_LIST = OpenSource(
    source=ATS_BOARD_LIST_SOURCE,
    host=ATS_HOST,
    licence="ats-scrapers: code MIT, dataset CC0 1.0",
    pages=ats_pages,
    parse=ats_parse,
)
