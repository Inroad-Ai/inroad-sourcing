"""The company list Explore reads (industry_companies_raw) and the label
the sort step gave each company (industry_labels), plus the read of the
register leads they come from. register_discoveries and portfolio_entries
are only read here, never written."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import Text, cast, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import JSONPATH, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.portfolio import PortfolioEntry
from app.models.register_discovery import RegisterDiscovery
from app.pipelines.industry_explore.core import facts
from app.pipelines.industry_explore.models.industry_company import IndustryCompanyRaw, IndustryLabel


@dataclass(frozen=True)
class LeadRow:
    source: str
    external_id: str
    name: str
    domain: str
    hint: str | None
    tags: str | None
    description: str | None
    url: str | None


def _data(key: str) -> Any:
    return RegisterDiscovery.raw_data[key].astext


def _tags() -> Any:
    data = RegisterDiscovery.raw_data
    return (
        func.coalesce(cast(data["tags"], Text), "")
        + literal(" ")
        + func.coalesce(cast(data["industries"], Text), "")
    )


async def leads(
    db: AsyncSession, *, pattern: str, limit: int, seeded_for: str | None = None
) -> list[LeadRow]:
    """Register leads with a website whose industry hint, tags or industries
    match `pattern` (a case-insensitive Postgres regex). Most recent first,
    so a capped read keeps the live sources. With `seeded_for`, only the
    leads that industry's own search stored, whatever their hint."""
    hint_text = func.coalesce(RegisterDiscovery.industry_hint, "") + literal(" ") + _tags()
    statement = (
        select(
            RegisterDiscovery.source,
            RegisterDiscovery.external_id,
            RegisterDiscovery.company_name,
            RegisterDiscovery.domain,
            RegisterDiscovery.industry_hint,
            _tags(),
            func.coalesce(
                _data("one_liner"),
                _data("tagline"),
                _data("long_description"),
                _data("description"),
            ),
            func.coalesce(_data("yc_url"), _data("betalist_url"), _data("url")),
        )
        .where(
            RegisterDiscovery.domain.is_not(None),
            RegisterDiscovery.external_id.startswith(f"{seeded_for}:")
            if seeded_for
            else hint_text.op("~*")(pattern),
        )
        .order_by(RegisterDiscovery.discovered_at.desc())
        .limit(limit)
    )
    return [
        LeadRow(source=s, external_id=e, name=n, domain=d, hint=h, tags=t, description=x, url=u)
        for s, e, n, d, h, t, x, u in await db.execute(statement)
    ]


async def portfolio_listings(db: AsyncSession, *, domains: Sequence[str]) -> dict[str, list[str]]:
    """Investors whose portfolio page still lists each domain."""
    if not domains:
        return {}
    rows = await db.execute(
        select(PortfolioEntry.domain, PortfolioEntry.investor_slug).where(
            PortfolioEntry.domain.in_(domains), PortfolioEntry.gone_at.is_(None)
        )
    )
    found: dict[str, list[str]] = {}
    for domain, slug in rows:
        found.setdefault(domain, []).append(slug)
    return found


@dataclass(frozen=True)
class ListedFounder:
    domain: str
    name: str
    role: str
    url: str | None


async def listed_founders(
    db: AsyncSession, *, domains: Sequence[str], per_company: int
) -> list[ListedFounder]:
    """Founders a company's YC page names (stored by the lead-enrichment
    cron as raw_data.founders: name and title only)."""
    if not domains:
        return []
    rows = await db.execute(
        select(RegisterDiscovery.domain, RegisterDiscovery.raw_data)
        .where(
            RegisterDiscovery.domain.in_(domains),
            RegisterDiscovery.raw_data.has_key("founders"),
        )
        .order_by(RegisterDiscovery.domain, RegisterDiscovery.discovered_at.desc())
    )
    found: list[ListedFounder] = []
    seen: set[tuple[str, str]] = set()
    count: dict[str, int] = {}
    for domain, data in rows:
        url = (data or {}).get("yc_url")
        for founder in (data or {}).get("founders") or []:
            if not isinstance(founder, dict):
                continue
            name = " ".join(str(founder.get("name") or "").split())
            if not name or (domain, name.casefold()) in seen or count.get(domain, 0) >= per_company:
                continue
            seen.add((domain, name.casefold()))
            count[domain] = count.get(domain, 0) + 1
            role = " ".join(str(founder.get("role") or "Founder").split())[:80]
            found.append(ListedFounder(domain, name[:120], role, url))
    return found


async def stored(db: AsyncSession, *, domains: Sequence[str]) -> dict[str, IndustryCompanyRaw]:
    if not domains:
        return {}
    rows = await db.scalars(
        select(IndustryCompanyRaw).where(IndustryCompanyRaw.domain.in_(domains))
    )
    return {row.domain: row for row in rows}


async def company_facts(
    db: AsyncSession, *, domains: Sequence[str]
) -> dict[str, facts.CompanyFacts]:
    """The founding year, team size and country for each domain, read from its
    register leads newest first (core/facts.company_facts). Domains with no
    lead that carries a fact are left out of the result."""
    if not domains:
        return {}
    rows = await db.execute(
        select(
            RegisterDiscovery.domain,
            RegisterDiscovery.raw_data,
            RegisterDiscovery.country,
        )
        .where(RegisterDiscovery.domain.in_(list(domains)))
        .order_by(RegisterDiscovery.domain, RegisterDiscovery.discovered_at.desc())
    )
    leads: dict[str, list[facts.RawLead]] = {}
    for domain, data, country in rows:
        leads.setdefault(domain, []).append(facts.RawLead(raw_data=data or {}, country=country))
    this_year = date.today().year
    return {
        domain: facts.company_facts(rows, this_year=this_year) for domain, rows in leads.items()
    }


# Rows per insert: 9 columns each stays far under the 32,767 bind limit.
SAVE_CHUNK = 1000

_RAW_UPDATED = (
    "name",
    "description",
    "description_source",
    "description_url",
    "hints",
    "sources",
    "content_hash",
)


async def save_companies(db: AsyncSession, *, rows: Iterable[dict[str, Any]]) -> int:
    """Inserts or updates by domain. Rows whose content is unchanged are not
    rewritten, so updated_at says when a company really changed."""
    values = list(rows)
    for start in range(0, len(values), SAVE_CHUNK):
        statement = insert(IndustryCompanyRaw).values(values[start : start + SAVE_CHUNK])
        excluded = statement.excluded
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=["domain"],
                set_={**{c: excluded[c] for c in _RAW_UPDATED}, "updated_at": func.now()},
                where=(IndustryCompanyRaw.content_hash != excluded.content_hash)
                | (IndustryCompanyRaw.sources != excluded.sources),
            )
        )
    await db.commit()
    return len(values)


async def save_site_read(
    db: AsyncSession,
    *,
    domain: str,
    status: str,
    description: str | None,
    url: str | None,
    content_hash: str | None,
    checked_at: datetime,
) -> None:
    values: dict[str, Any] = {"site_status": status, "last_checked_at": checked_at}
    if description:
        values |= {
            "description": description,
            "description_source": "homepage",
            "description_url": url,
            "content_hash": content_hash,
            "updated_at": func.now(),
        }
    await db.execute(
        update(IndustryCompanyRaw).where(IndustryCompanyRaw.domain == domain).values(**values)
    )
    await db.commit()


async def labels(
    db: AsyncSession, *, domains: Sequence[str], scope: str
) -> dict[str, IndustryLabel]:
    if not domains:
        return {}
    rows = await db.scalars(
        select(IndustryLabel).where(IndustryLabel.domain.in_(domains), IndustryLabel.scope == scope)
    )
    return {row.domain: row for row in rows}


async def save_labels(db: AsyncSession, *, rows: Iterable[dict[str, Any]]) -> int:
    values = list(rows)
    if not values:
        return 0
    statement = insert(IndustryLabel).values(values)
    excluded = statement.excluded
    columns = [c for c in values[0] if c not in ("domain", "scope")]
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=["domain", "scope"],
            set_={**{c: excluded[c] for c in columns}, "labeled_at": func.now()},
        )
    )
    await db.commit()
    return len(values)


# Any source but the company file: those rows are a copy from one day.
_LIVE_SOURCE = cast('$[*] ? (@.source != "company_dataset")', JSONPATH)


async def accepted(
    db: AsyncSession, *, industry_slug: str
) -> list[tuple[IndustryLabel, IndustryCompanyRaw]]:
    """Every company the sort step put in the industry whose label still
    matches its text, with its row. A closed site (unreadable on its last
    check) is left out, and so is a company known only from the company
    file until its own site was opened (LLD step 2)."""
    rows = await db.execute(
        select(IndustryLabel, IndustryCompanyRaw)
        .join(IndustryCompanyRaw, IndustryCompanyRaw.domain == IndustryLabel.domain)
        .where(
            IndustryLabel.industry_slug == industry_slug,
            IndustryLabel.verdict == "accepted",
            IndustryLabel.content_hash == IndustryCompanyRaw.content_hash,
            IndustryCompanyRaw.site_status.is_distinct_from("unreadable"),
            or_(
                IndustryCompanyRaw.site_status == "ok",
                func.jsonb_path_exists(IndustryCompanyRaw.sources, _LIVE_SOURCE),
            ),
        )
        .order_by(IndustryCompanyRaw.domain)
    )
    return [(label, company) for label, company in rows.all()]


async def seeded_sources(db: AsyncSession, *, slug: str, sources: Sequence[str]) -> set[str]:
    """Which seed sources already stored leads for this industry."""
    rows = await db.scalars(
        select(RegisterDiscovery.source)
        .where(
            RegisterDiscovery.source.in_(list(sources)),
            RegisterDiscovery.external_id.startswith(f"{slug}:"),
        )
        .distinct()
    )
    return set(rows)
