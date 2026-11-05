"""What earlier research of the same domain still answers. A company's
profile, products and leadership change over weeks, its openings daily
(CATEGORY_FRESHNESS), so a new run re-extracts only what is stale, and a
category a run did not produce (skipped as fresh, or failed) is taken from
the latest earlier run that has it rather than shown as empty."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import research_run as research_run_db
from app.db import source_document as source_document_db
from app.db import structured_fact as structured_fact_db
from app.domain.extraction import ExtractionWarningCode, ExtractorType, FactType
from app.domain.research_dossier import (
    CATEGORY_EXTRACTOR,
    CATEGORY_FRESHNESS,
    FACT_CATEGORY,
    Category,
)
from app.models.evidence_excerpt import EvidenceExcerpt
from app.models.research_run import ResearchRun
from app.models.structured_fact import StructuredFact


@dataclass(frozen=True)
class CarriedFacts:
    """Facts of one category from an earlier run, with that run's pages."""

    researched_at: datetime
    rows: list[tuple[StructuredFact, list[EvidenceExcerpt]]]
    url_of: dict[UUID, str]


def category_of(fact_type: str) -> Category | None:
    try:
        return FACT_CATEGORY[FactType(fact_type)]
    except (ValueError, KeyError):
        return None


async def fresh_extractors(
    db: AsyncSession, *, caller_service: str, domain: str, now: datetime
) -> frozenset[ExtractorType]:
    """Extractors whose category an earlier run answered within its
    freshness window: the new run skips them. Not an extractor the provider
    failed in that run: one fact from the pages that did get read would
    otherwise keep the rest of the category empty for the whole window."""
    runs = await research_run_db.earlier_completed(
        db, caller_service=caller_service, domain=domain, before=now
    )
    types_by_run = await structured_fact_db.fact_types_by_run(
        db, research_run_ids=[run.id for run in runs]
    )
    fresh: set[ExtractorType] = set()
    for run in runs:
        failed = _failed_extractors(run)
        for fact_type in types_by_run.get(run.id, set()):
            category = category_of(fact_type)
            if (
                category in CATEGORY_EXTRACTOR
                and CATEGORY_EXTRACTOR[category] not in failed
                and run.completed_at is not None
                and run.completed_at + CATEGORY_FRESHNESS[category] > now
            ):
                fresh.add(CATEGORY_EXTRACTOR[category])
    return frozenset(fresh)


def _failed_extractors(run: ResearchRun) -> set[str]:
    warnings = (run.extraction_summary or {}).get("warnings") or []
    return {
        w.get("extractor")
        for w in warnings
        if w.get("code") == ExtractionWarningCode.PROVIDER_FAILURE.value
    }


async def carried_facts(
    db: AsyncSession, *, run: ResearchRun, missing: set[Category]
) -> dict[Category, CarriedFacts]:
    """For each missing category, its facts from the newest earlier run that
    has some."""
    if not missing or run.completed_at is None:
        return {}
    carried: dict[Category, CarriedFacts] = {}
    for earlier in await research_run_db.earlier_completed(
        db, caller_service=run.caller_service, domain=run.domain, before=run.completed_at
    ):
        wanted = missing - carried.keys()
        if not wanted:
            break
        rows = await structured_fact_db.list_with_evidence(db, research_run_id=earlier.id)
        by_category: dict[Category, list[tuple[StructuredFact, list[EvidenceExcerpt]]]] = {}
        for fact, excerpts in rows:
            category = category_of(fact.fact_type)
            if category in wanted:
                by_category.setdefault(category, []).append((fact, excerpts))
        if not by_category:
            continue
        documents = await source_document_db.get_by_research_run_id(db, research_run_id=earlier.id)
        url_of = {doc.id: doc.final_url for doc in documents}
        for category, category_rows in by_category.items():
            carried[category] = CarriedFacts(
                researched_at=earlier.completed_at or earlier.created_at,
                rows=category_rows,
                url_of=url_of,
            )
    return carried
