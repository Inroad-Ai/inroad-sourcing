"""Persistence for structured facts. Bulk-insert per research run, no
per-fact transaction - written atomically alongside the run's completion
and evidence excerpts (see app/jobs/research_company.py)."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.extraction import ValidatedFact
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
