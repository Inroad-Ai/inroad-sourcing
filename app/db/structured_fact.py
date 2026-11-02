"""Persistence for structured facts. Bulk-insert per research run, no
per-fact transaction - written atomically alongside the run's completion
and evidence excerpts (see app/jobs/research_company.py)."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.extraction import ValidatedFact
from app.models.evidence_excerpt import EvidenceExcerpt
from app.models.structured_fact import StructuredFact


async def bulk_insert(
    db: AsyncSession, *, research_run_id: uuid.UUID, facts: list[ValidatedFact]
) -> list[StructuredFact]:
    """Does not commit - caller commits alongside mark_completed in the
    same transaction. Returns the inserted ORM rows (with their generated
    ids) so the caller can attach evidence_excerpts to the right fact_id
    without a round trip."""
    rows = []
    for fact in facts:
        row = StructuredFact(
            id=uuid.uuid4(),
            research_run_id=research_run_id,
            fact_type=fact.fact_type.value,
            value=fact.value,
            identity_key=fact.identity_key,
            extractor=fact.extractor_type.value,
            extractor_version=fact.extractor_version,
            provider=fact.provider,
            model=fact.model,
        )
        db.add(row)
        rows.append(row)
    await db.flush()
    return rows


async def list_with_evidence(
    db: AsyncSession, *, research_run_id: uuid.UUID
) -> list[tuple[StructuredFact, list[EvidenceExcerpt]]]:
    """Every fact of the run with its evidence, in a stable order."""
    facts = list(
        (
            await db.execute(
                select(StructuredFact)
                .where(StructuredFact.research_run_id == research_run_id)
                .order_by(StructuredFact.fact_type, StructuredFact.identity_key, StructuredFact.id)
            )
        )
        .scalars()
        .all()
    )
    if not facts:
        return []
    excerpts = (
        (
            await db.execute(
                select(EvidenceExcerpt)
                .where(EvidenceExcerpt.fact_id.in_([fact.id for fact in facts]))
                .order_by(EvidenceExcerpt.fact_id, EvidenceExcerpt.id)
            )
        )
        .scalars()
        .all()
    )
    by_fact: dict[uuid.UUID, list[EvidenceExcerpt]] = {}
    for excerpt in excerpts:
        by_fact.setdefault(excerpt.fact_id, []).append(excerpt)
    return [(fact, by_fact.get(fact.id, [])) for fact in facts]


async def fact_types_by_run(
    db: AsyncSession, *, research_run_ids: list[uuid.UUID]
) -> dict[uuid.UUID, set[str]]:
    if not research_run_ids:
        return {}
    rows = await db.execute(
        select(StructuredFact.research_run_id, StructuredFact.fact_type)
        .where(StructuredFact.research_run_id.in_(research_run_ids))
        .distinct()
    )
    found: dict[uuid.UUID, set[str]] = {}
    for run_id, fact_type in rows.all():
        found.setdefault(run_id, set()).add(fact_type)
    return found
