"""Searching the opportunity index: a request in, companies with their
evidence out, strongest first. Reads stored public data only; nothing is
fetched and no model is called, so it answers in the time of a few indexed
queries."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.pipelines.job_seeker.core import policy
from app.pipelines.job_seeker.core.evidence import EvidenceIn
from app.pipelines.job_seeker.core.query import build_query
from app.pipelines.job_seeker.core.ranking import rank
from app.pipelines.job_seeker.db import evidence as evidence_db
from app.pipelines.job_seeker.schemas.search import (
    CoverageResponse,
    CoverageRow,
    EvidenceOut,
    OpportunityOut,
    OpportunityRequest,
    OpportunityResponse,
)


def _out(item: EvidenceIn) -> EvidenceOut:
    return EvidenceOut(
        evidence_type=item.evidence_type,
        tier=item.tier,
        source=item.source,
        title=item.title,
        url=item.url,
        excerpt=item.excerpt,
        locations=list(item.locations),
        countries=list(item.countries),
        workplace_type=item.workplace_type,
        event_at=item.event_at,
        observed_at=item.observed_at,
    )


async def search(
    db: AsyncSession, request: OpportunityRequest, *, now: datetime | None = None
) -> OpportunityResponse:
    now = now or datetime.now(UTC)
    query = build_query(
        roles=request.roles,
        keywords=request.keywords,
        locations=request.locations,
        remote=request.remote,
        onsite=request.onsite,
        relocation=request.relocation,
        relocation_places=request.relocation_places,
        include_early=request.include_early,
        limit=request.limit,
    )
    matches = await evidence_db.search_role_matches(
        db, query, now=now, limit=query.limit * policy.SEARCH_ROWS_PER_COMPANY
    )
    domains = list(dict.fromkeys(m.domain for m in matches))
    groups: dict[str, dict[tuple[str, str], EvidenceIn]] = defaultdict(dict)
    for item in [*matches, *await evidence_db.company_evidence(db, domains, now=now)]:
        groups[item.domain][(item.source, item.external_ref)] = item
    if query.include_early:
        for item in await evidence_db.early_only(
            db, query, now=now, exclude=domains, limit=policy.SEARCH_MAX_EARLY_ONLY
        ):
            groups[item.domain][(item.source, item.external_ref)] = item

    ranked = rank(
        {domain: list(items.values()) for domain, items in groups.items()},
        keywords=query.keywords,
        home_country=query.home_country,
        now=now,
    )[: query.limit]
    names = await evidence_db.company_names(db, [r.domain for r in ranked])
    return OpportunityResponse(
        items=[
            OpportunityOut(
                domain=r.domain,
                company_name=names.get(r.domain),
                tier=r.tier,
                score=round(r.score, 1),
                countries=sorted({c for e in r.evidence for c in e.countries}),
                evidence=[_out(e) for e in r.evidence],
            )
            for r in ranked
        ],
        searched_at=now,
    )


async def coverage(db: AsyncSession, *, now: datetime | None = None) -> CoverageResponse:
    now = now or datetime.now(UTC)
    rows = await evidence_db.coverage(db, now=now)
    return CoverageResponse(
        rows=[CoverageRow.model_validate(r) for r in rows],
        positions=await evidence_db.progress_lag(db),
        checked_at=now,
    )
