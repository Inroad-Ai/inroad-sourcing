"""Reads and writes of the opportunity index. The only SQL for it. Sourcing
tables have no user_id: this is public data about companies."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.register_discovery import RegisterDiscovery
from app.pipelines.job_seeker.core.evidence import EvidenceIn, EvidenceType, Status, Tier
from app.pipelines.job_seeker.core.policy import PROJECT_LOCK_KEY, SEARCH_ROWS_PER_COMPANY
from app.pipelines.job_seeker.core.query import OpportunityQuery, PlaceRule
from app.pipelines.job_seeker.models.opportunity import OpportunityEvidence as OE
from app.pipelines.job_seeker.models.opportunity import OpportunityIndexProgress as Progress

_ACTIVE = Status.ACTIVE.value
_ROLE_KINDS = (EvidenceType.OPEN_ROLE.value, EvidenceType.HIRING_POST.value)
_COMPANY_KINDS = (EvidenceType.HIRING_POST.value, EvidenceType.FUNDING.value)
_TIER_RANK = case(
    (OE.tier == Tier.OPEN_ROLE.value, 0), (OE.tier == Tier.LIKELY_HIRING.value, 1), else_=2
)


def to_evidence(row: OE) -> EvidenceIn:
    return EvidenceIn(
        domain=row.domain,
        evidence_type=EvidenceType(row.evidence_type),
        source=row.source,
        external_ref=row.external_ref,
        title=row.title,
        url=row.url,
        observed_at=row.observed_at,
        excerpt=row.excerpt,
        role_tokens=tuple(row.role_tokens),
        countries=tuple(row.countries),
        locations=tuple(row.locations),
        workplace_type=row.workplace_type,
        event_at=row.event_at,
    )


def _values(item: EvidenceIn) -> dict[str, Any]:
    return {
        "domain": item.domain,
        "evidence_type": item.evidence_type.value,
        "tier": item.tier.value,
        "source": item.source,
        "external_ref": item.external_ref,
        "title": item.title,
        "url": item.url,
        "excerpt": item.excerpt,
        "role_tokens": list(item.role_tokens),
        "countries": list(item.countries),
        "locations": list(item.locations),
        "workplace_type": item.workplace_type,
        "event_at": item.event_at,
        "observed_at": item.observed_at,
        "fresh_until": item.fresh_until,
        "status": _ACTIVE,
    }


async def upsert_many(db: AsyncSession, items: list[EvidenceIn]) -> int:
    """Stores each piece of evidence, or refreshes it when `(source,
    external_ref)` is already there (and makes it active again). Never
    commits: the caller's batch decides."""
    if not items:
        return 0
    # One statement may not name the same row twice: the last sighting wins.
    latest = {(i.source, i.external_ref): i for i in items}
    statement = insert(OE).values([_values(i) for i in latest.values()])
    excluded = statement.excluded
    await db.execute(
        statement.on_conflict_do_update(
            constraint="opportunity_evidence_identity_key",
            set_={
                "domain": excluded.domain,
                "title": excluded.title,
                "url": excluded.url,
                "excerpt": excluded.excerpt,
                "role_tokens": excluded.role_tokens,
                "countries": excluded.countries,
                "locations": excluded.locations,
                "workplace_type": excluded.workplace_type,
                "event_at": excluded.event_at,
                "observed_at": excluded.observed_at,
                "fresh_until": excluded.fresh_until,
                "status": _ACTIVE,
                "updated_at": func.now(),
            },
        )
    )
    return len(latest)


async def expire_refs(db: AsyncSession, *, source_like: str, external_refs: list[str]) -> int:
    """Expires the evidence a source no longer stands behind (a posting that
    closed, a signal that was invalidated)."""
    if not external_refs:
        return 0
    result = await db.execute(
        update(OE)
        .where(
            OE.source.like(source_like),
            OE.external_ref.in_(external_refs),
            OE.status == _ACTIVE,
        )
        .values(status=Status.EXPIRED.value, updated_at=func.now())
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def expire_stale(db: AsyncSession, *, now: datetime) -> int:
    result = await db.execute(
        update(OE)
        .where(OE.status == _ACTIVE, OE.fresh_until <= now)
        .values(status=Status.EXPIRED.value, updated_at=func.now())
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def purge_expired(db: AsyncSession, *, before: datetime) -> int:
    result = await db.execute(
        delete(OE).where(OE.status == Status.EXPIRED.value, OE.updated_at < before)
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def get_position(db: AsyncSession, name: str) -> tuple[datetime, UUID] | None:
    row = (await db.execute(select(Progress).where(Progress.name == name))).scalar_one_or_none()
    return (row.position_at, row.position_id) if row else None


async def set_position(db: AsyncSession, name: str, at: datetime, row_id: UUID) -> None:
    statement = insert(Progress).values(name=name, position_at=at, position_id=row_id)
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=[Progress.name],
            set_={
                "position_at": statement.excluded.position_at,
                "position_id": statement.excluded.position_id,
                "updated_at": func.now(),
            },
        )
    )


def _place_clause(rule: PlaceRule, home: str | None) -> Any:
    if rule is PlaceRule.HOME_ONLY and home:
        # Unknown country is not "elsewhere": it stays.
        return or_(func.cardinality(OE.countries) == 0, OE.countries.contains([home]))
    if rule is PlaceRule.REMOTE_ONLY:
        return or_(
            OE.evidence_type != EvidenceType.OPEN_ROLE.value,
            OE.workplace_type.is_(None),
            OE.workplace_type == "remote",
        )
    return None


async def search_role_matches(
    db: AsyncSession,
    query: OpportunityQuery,
    *,
    now: datetime,
    limit: int,
    per_company: int = SEARCH_ROWS_PER_COMPANY,
) -> list[EvidenceIn]:
    """Openings and hiring posts whose words hold every word of a searched
    role, strongest tier first, newest first within it."""
    if not query.role_sets:
        return []
    conditions = [
        OE.status == _ACTIVE,
        OE.fresh_until > now,
        OE.evidence_type.in_(_ROLE_KINDS),
        or_(*(OE.role_tokens.contains(list(words)) for words in query.role_sets)),
    ]
    place = _place_clause(query.place_rule, query.home_country)
    if place is not None:
        conditions.append(place)
    # At most `per_company` rows a company, so one large board cannot fill
    # the page and push every other company out.
    ranked = (
        select(
            OE.id,
            func.row_number()
            .over(
                partition_by=OE.domain,
                order_by=(_TIER_RANK, OE.event_at.desc().nulls_last(), OE.id),
            )
            .label("n"),
        )
        .where(and_(*conditions))
        .subquery()
    )
    rows = await db.execute(
        select(OE)
        .join(ranked, ranked.c.id == OE.id)
        .where(ranked.c.n <= per_company)
        .order_by(_TIER_RANK, OE.event_at.desc().nulls_last(), OE.id)
        .limit(limit)
    )
    return [to_evidence(r) for r in rows.scalars()]


async def company_evidence(
    db: AsyncSession, domains: list[str], *, now: datetime
) -> list[EvidenceIn]:
    """Company-level evidence (hiring posts, funding) for the given domains,
    whether or not it names the searched role: it says the company is hiring
    or just funded, which a person should see beside an opening."""
    if not domains:
        return []
    rows = await db.execute(
        select(OE).where(
            OE.domain.in_(domains),
            OE.status == _ACTIVE,
            OE.fresh_until > now,
            OE.evidence_type.in_(_COMPANY_KINDS),
        )
    )
    return [to_evidence(r) for r in rows.scalars()]


async def early_only(
    db: AsyncSession,
    query: OpportunityQuery,
    *,
    now: datetime,
    exclude: list[str],
    limit: int,
) -> list[EvidenceIn]:
    """Recently funded companies with nothing else, newest first. Only for a
    caller that asked, and only where the country is known to fit."""
    conditions = [
        OE.status == _ACTIVE,
        OE.fresh_until > now,
        OE.evidence_type == EvidenceType.FUNDING.value,
    ]
    if exclude:
        conditions.append(OE.domain.notin_(exclude))
    if query.place_rule is PlaceRule.HOME_ONLY and query.home_country:
        conditions.append(OE.countries.contains([query.home_country]))
    rows = await db.execute(
        select(OE).where(and_(*conditions)).order_by(OE.event_at.desc().nulls_last()).limit(limit)
    )
    return [to_evidence(r) for r in rows.scalars()]


async def company_names(db: AsyncSession, domains: list[str]) -> dict[str, str]:
    """The newest register name for each domain that has one."""
    if not domains:
        return {}
    rows = await db.execute(
        select(RegisterDiscovery.domain, RegisterDiscovery.company_name)
        .where(RegisterDiscovery.domain.in_(domains))
        .order_by(RegisterDiscovery.discovered_at.asc())
    )
    names: dict[str, str] = {}
    for domain, name in rows:
        if domain:
            names[domain] = name  # later rows are newer and win
    return names


_COVERAGE = text(
    """
    SELECT coalesce(c.country, '') AS country, e.tier, count(DISTINCT e.domain)::int AS companies,
           count(*)::int AS evidence
    FROM sourcing.opportunity_evidence e
    LEFT JOIN LATERAL unnest(
        CASE WHEN cardinality(e.countries) = 0 THEN ARRAY[NULL]::text[] ELSE e.countries END
    ) AS c(country) ON true
    WHERE e.status = 'active' AND e.fresh_until > :now
    GROUP BY 1, 2
    ORDER BY 1, 2
    """
)


async def coverage(db: AsyncSession, *, now: datetime) -> list[dict[str, Any]]:
    """Active evidence by country and tier. An empty country is evidence whose
    country is not known."""
    rows = await db.execute(_COVERAGE, {"now": now})
    return [dict(r._mapping) for r in rows]


_TIER_TOTALS = text(
    """
    SELECT tier, count(DISTINCT domain)::int AS companies, count(*)::int AS evidence
    FROM sourcing.opportunity_evidence
    WHERE status = 'active' AND fresh_until > :now
    GROUP BY 1
    """
)


async def tier_totals(db: AsyncSession, *, now: datetime) -> dict[str, dict[str, int]]:
    """Companies and evidence per tier, each counted once (the coverage rows
    count a row once per country it names, so they cannot be summed)."""
    rows = await db.execute(_TIER_TOTALS, {"now": now})
    return {r.tier: {"companies": r.companies, "evidence": r.evidence} for r in rows}


async def try_lock(db: AsyncSession) -> bool:
    """A session-level lock: held until unlock() or the connection closes."""
    return bool(await db.scalar(select(func.pg_try_advisory_lock(PROJECT_LOCK_KEY))))


async def unlock(db: AsyncSession) -> None:
    await db.execute(select(func.pg_advisory_unlock(PROJECT_LOCK_KEY)))


async def progress_lag(db: AsyncSession) -> dict[str, datetime]:
    rows = await db.execute(select(Progress.name, Progress.position_at))
    return {name: at for name, at in rows}
