"""What grows the shared data pool: facts whose quote is on a page we read, and
companies found anywhere added to the company data search reads. Public facts
only: never a person, a user id or anything from a profile."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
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


_SAME = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-"}
)


def _squash(text: str) -> str:
    """Text as compared for a quote: page text puts inline elements on their own lines
    ("builds\nbatteries\n, for"), and models straighten quotes and dashes."""
    flat = " ".join(text.translate(_SAME).split()).lower()
    return re.sub(r" ([,.;:!?)])", r"\1", flat)


def _is_about(finding: dict[str, Any], page: Any) -> bool:
    """A page of the company's own site that names it: otherwise one real quote could
    vouch for any domain. A page on another host, or one that only mentions the
    domain, leaves the finding a stored fact and never a company."""
    host = company_host(f"https://{finding.get('domain') or ''}")
    return (
        host is not None and page.domain == host and _squash(finding["name"]) in _squash(page.text)
    )


def _supported(industry: str | None, text: str) -> str | None:
    """The industry label only when the company's own page uses most of its words: the
    pool is shared, and a page could steer the model into any label."""
    words = [w for w in _squash(industry or "").split() if len(w) >= 4]
    page = _squash(text)
    if not words or sum(w.rstrip("s") in page for w in words) * 2 < len(words):
        return None
    return industry


async def save_findings(db: AsyncSession, findings: list[dict[str, Any]]) -> Saved:
    accepted = 0
    companies: list[tuple[str, str, str | None, str | None]] = []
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
            industry = _supported(finding.get("industry"), page.text)
            companies.append((finding["name"], page.domain, finding.get("country"), industry))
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


async def add_companies(db: AsyncSession, source: str, companies: Sequence[tuple[Any, ...]]) -> int:
    """(name, domain or URL, country[, industry]). A domain already held is left alone,
    so a known country is never hidden by an unknown one. Does not commit."""
    wanted: dict[str, tuple[str, str | None, str | None]] = {}
    for name, site, country, *rest in companies:
        host = company_host(site if "://" in site else f"https://{site}")
        industry = " ".join(str(rest[0] or "").split())[:80] or None if rest else None
        if host and name.strip():
            wanted.setdefault(host, (name.strip()[:200], country, industry))
    # A company only agents added is not held: a better source still adds its row.
    held = await pool_db.held_domains(
        db, list(wanted), ignoring=AGENT_SOURCE if source != AGENT_SOURCE else None
    )
    entries = [
        RegisterEntry(source, host, name, country or "unknown", industry_hint=industry, domain=host)
        for host, (name, country, industry) in wanted.items()
        if host not in held
    ]
    return await register_db.insert_batch(db, entries) if entries else 0
