"""What grows the shared data pool: facts whose quote is on a page we read, and
companies found anywhere added to the company data search reads. Public facts
only: never a person, a user id or anything from a profile."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import register_discoveries as register_db
from app.db import web_pool as pool_db
from app.domain.register_discovery import RegisterEntry, company_host
from app.schemas.web import MIN_QUOTE_CHARS

logger = logging.getLogger(__name__)

AGENT_SOURCE = "agent_web"


@dataclass(frozen=True)
class Saved:
    accepted: int
    rejected: int


def _squash(text: str) -> str:
    return " ".join(text.split()).lower()


def _is_about(finding: dict[str, Any], page: Any) -> bool:
    """A page that really is about the company it names, at the domain it names:
    otherwise one real quote could vouch for anything. Not promoted, still a fact."""
    domain = (finding.get("domain") or "").lower().removeprefix("www.")
    if not domain:
        return False
    text = _squash(page.text)
    names_it = _squash(finding["name"]) in text
    at_its_site = page.domain == domain or page.domain.endswith(f".{domain}") or domain in text
    return names_it and at_its_site


async def save_findings(db: AsyncSession, findings: list[dict[str, Any]]) -> Saved:
    accepted = 0
    companies: list[tuple[str, str, str | None]] = []
    for finding in findings:
        page = await pool_db.get_page(db, finding["url"])
        quote = _squash(finding["quote"])
        if page is None or len(quote) < MIN_QUOTE_CHARS or quote not in _squash(page.text):
            continue
        await pool_db.insert_finding(
            db,
            {
                "kind": finding["kind"],
                "name": finding["name"],
                "domain": finding.get("domain"),
                "quote": finding["quote"],
                "page_url": finding["url"],
            },
        )
        accepted += 1
        if finding["kind"] == "company" and _is_about(finding, page):
            companies.append((finding["name"], finding["domain"], finding.get("country")))
    await add_companies(db, AGENT_SOURCE, companies)
    await db.commit()
    return Saved(accepted, len(findings) - accepted)


# Search results that are businesses, not people or groups.
_BUSINESS_KINDS = frozenset({"company", "place"})


def companies_in(results: list[dict[str, Any]]) -> list[tuple[str, str, str | None]]:
    found: list[tuple[str, str, str | None]] = []
    for item in results:
        site = item.get("domain") or item.get("url")
        if site and item.get("name") and item.get("kind", "company") in _BUSINESS_KINDS:
            found.append((str(item["name"]), str(site), None))
    return found


async def keep_from_search(db: AsyncSession, source: str, results: list[dict[str, Any]]) -> None:
    """A finished search's businesses join the company data. Its own commit: a
    failure here must never undo the search."""
    try:
        await add_companies(db, source, companies_in(results))
        await db.commit()
    except Exception:  # noqa: BLE001 - the pool is a bonus; the search stands
        logger.warning("web_pool.keep_failed", exc_info=True)


async def add_companies(
    db: AsyncSession, source: str, companies: list[tuple[str, str, str | None]]
) -> int:
    """(name, domain or URL, country). A domain already held is left alone, so a
    known country is never hidden by an unknown one. Does not commit."""
    wanted: dict[str, tuple[str, str | None]] = {}
    for name, site, country in companies:
        host = company_host(site if "://" in site else f"https://{site}")
        if host and name.strip():
            wanted.setdefault(host, (name.strip()[:200], country))
    # A company only agents added is not held: a better source still adds its row.
    held = await pool_db.held_domains(
        db, list(wanted), ignoring=AGENT_SOURCE if source != AGENT_SOURCE else None
    )
    entries = [
        RegisterEntry(source, host, name, country or "unknown", domain=host)
        for host, (name, country) in wanted.items()
        if host not in held
    ]
    return await register_db.insert_batch(db, entries) if entries else 0
