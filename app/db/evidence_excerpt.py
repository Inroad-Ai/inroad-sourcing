"""Persistence for evidence excerpts. Bulk-insert per research run, no
per-excerpt transaction - written atomically alongside structured_facts
and the run's completion (see app/jobs/research_company.py)."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.extraction import ValidatedFact
from app.models.evidence_excerpt import EvidenceExcerpt
from app.models.structured_fact import StructuredFact


async def bulk_insert(
    db: AsyncSession, *, facts: list[ValidatedFact], fact_rows: list[StructuredFact]
) -> None:
    """`facts` and `fact_rows` must be the same length and in the same
    order - app/db/structured_fact.py's bulk_insert returns fact_rows in
    the order it received `facts`, so zipping them here pairs each
    ValidatedFact with the StructuredFact row holding its real id."""
    for fact, row in zip(facts, fact_rows, strict=True):
        for evidence in fact.evidence:
            db.add(
                EvidenceExcerpt(
                    fact_id=row.id,
                    source_document_id=evidence.source_document_id,
                    excerpt=evidence.excerpt,
                    chunk_index=evidence.chunk_index,
                    start_offset=evidence.start_offset,
                    end_offset=evidence.end_offset,
                )
            )
    await db.flush()
