"""Assembles the structured research dossier (schema version 2) for a
caller's own completed run: facts grouped by category, products, leaders
named on the company's site, hiring statements plus the openings on the
job boards the site links to, the pages read, per-category coverage and
freshness, partial failures, and provider usage.

Read-only. Ownership is the same as /results: another caller's run is 404.
Jobs come from the shared job tables (public data) and are as current as
each board's last scan, which the response states per board."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.service_auth import ServiceCaller
from app.db import careers_openings as careers_openings_db
from app.db import job_reads
from app.db import research_run as research_run_db
from app.db import source_document as source_document_db
from app.db import structured_fact as structured_fact_db
from app.discovery import visa_statement
from app.discovery.posting_contacts import posting_contacts
from app.discovery.posting_skills import posting_skills
from app.domain.extraction import FactType
from app.domain.research_dossier import (
    CATEGORY_EXTRACTOR,
    CATEGORY_FRESHNESS,
    DOSSIER_SCHEMA_VERSION,
    FACT_CATEGORY,
    Category,
    Coverage,
    CoverageStatus,
    JobAvailability,
    extractors_for_pages,
    fact_coverage,
    job_availability,
    openings_coverage,
)
from app.models.evidence_excerpt import EvidenceExcerpt
from app.models.structured_fact import StructuredFact
from app.schemas.research_dossier import (
    CategoryCoverage,
    CompanyResearchDossier,
    DossierDocument,
    DossierEvidence,
    DossierFact,
    DossierHiring,
    DossierJobBoard,
    DossierJobOpening,
    DossierLeader,
    DossierPostingContact,
    DossierProduct,
    PartialFailure,
    ProviderUsage,
)
from app.schemas.research_run import ResearchRunStatus
from app.services import research_memory
from app.utils.countries import country_code

_RUN_NOT_FOUND = AppError("research_run_not_found", "Research run not found", status_code=404)
_NOT_READY = AppError(
    "research_results_not_ready", "Results exist only for a completed run.", status_code=409
)
_CAREERS_PAGES = ("careers", "jobs")
# The opening's `provider` when it was read off the careers page, not a board.
CAREERS_PAGE_PROVIDER = "careers_page"
_EXCERPT_CHARS = 500
# Public messages only: the stored warning text can name a provider status.
_FAILURE_MESSAGES = {
    "provider_failure": "a page could not be read by the extraction model",
    "deadline_exceeded": "extraction stopped at its deadline; results are partial",
    "malformed_output": "the extraction model returned unusable output for a page",
}


async def get_research_dossier(
    db: AsyncSession, *, caller: ServiceCaller, run_id: UUID
) -> CompanyResearchDossier:
    run = await research_run_db.get_for_caller(db, caller_service=caller.service, run_id=run_id)
    if run is None:
        raise _RUN_NOT_FOUND
    if run.status != "completed":
        raise _NOT_READY

    documents = await source_document_db.get_by_research_run_id(db, research_run_id=run.id)
    url_of = {doc.id: doc.final_url for doc in documents}
    fact_rows = await structured_fact_db.list_with_evidence(db, research_run_id=run.id)
    boards = await job_reads.boards_for_domain(db, domain=run.domain)
    board_ids = [board.id for board in boards]
    postings = await job_reads.open_postings(db, board_ids=board_ids)
    counts = await job_reads.posting_counts(db, board_ids=board_ids)

    facts = _dossier_facts(fact_rows, url_of)
    # A category this run did not produce (skipped while still fresh, or a
    # failed extraction) comes from the latest earlier run that has it.
    produced = {category for category, _ in facts}
    carried = await research_memory.carried_facts(
        db, run=run, missing=set(CATEGORY_EXTRACTOR) - produced
    )
    for found in carried.values():
        facts += _dossier_facts(found.rows, found.url_of)

    def of(category: Category) -> list[DossierFact]:
        return [fact for cat, fact in facts if cat is category]

    overview = of(Category.OVERVIEW)
    products = [
        _product(fact) for fact in of(Category.PRODUCTS) if fact.fact_type == FactType.PRODUCT
    ]
    leadership = [_leader(fact) for fact in of(Category.LEADERSHIP)]
    board_by_id = {board.id: board for board in boards}
    openings = [
        DossierJobOpening(
            title=post.title,
            url=post.source_url,
            provider=board_by_id[post.board_id].provider,
            department=post.department,
            locations=list(post.locations or []),
            workplace_type=post.workplace_type,
            employment_type=post.employment_type,
            posted_at=post.posted_at,
            first_seen_at=post.first_seen_at,
            last_seen_at=post.last_seen_at,
            availability=job_availability(
                last_seen_at=post.last_seen_at,
                board_last_checked_at=board_by_id[post.board_id].last_checked_at,
                board_last_complete_scan_at=board_by_id[post.board_id].last_complete_scan_at,
            ).value,
            country=post.country,
            description_excerpt=(post.description_text or "")[:_EXCERPT_CHARS] or None,
            contacts=[
                DossierPostingContact(
                    relation=contact.relation.value,
                    name=contact.name,
                    title=contact.title,
                    email=contact.email,
                    excerpt=contact.excerpt,
                )
                for contact in posting_contacts(post.description_text, domain=run.domain)
            ],
            skills=posting_skills(post.description_text),
            visa_sponsorship=visa_statement.visa_sponsorship(post.description_text).value,
            relocation_support=visa_statement.relocation_support(post.description_text).value,
        )
        for post in postings
    ]
    # Only when no board is linked: the careers page then is the listing.
    from_careers_page = (
        []
        if boards
        else [
            DossierJobOpening(
                title=opening.title,
                url=opening.url,
                provider=CAREERS_PAGE_PROVIDER,
                locations=list(opening.locations),
                first_seen_at=run.completed_at or run.created_at,
                last_seen_at=run.completed_at or run.created_at,
                availability=JobAvailability.LISTED_ON_CAREERS_PAGE.value,
                country=next(filter(None, map(country_code, opening.locations)), None),
            )
            for opening in careers_openings_db.from_list(run.careers_openings)
        ]
    )
    openings += from_careers_page
    open_count = counts.get("open", 0) + len(from_careers_page)
    hiring = DossierHiring(
        statements=of(Category.HIRING),
        careers_pages=sorted(
            {doc.final_url for doc in documents if doc.page_type in _CAREERS_PAGES}
        ),
        boards=[
            DossierJobBoard(
                provider=board.provider,
                board_token=board.board_token,
                discovered_from_url=board.discovered_from_url,
                last_checked_at=board.last_checked_at,
                last_complete_scan_at=board.last_complete_scan_at,
            )
            for board in boards
        ],
        openings=openings,
        open_postings=open_count,
        closed_postings=counts.get("closed", 0),
        openings_truncated=open_count > len(openings),
    )

    summary = run.extraction_summary or {}
    warnings = summary.get("warnings") or []
    failed_extractors = {
        w.get("extractor")
        for w in warnings
        if w.get("code") in ("provider_failure", "deadline_exceeded")
    }
    conflicted_types = {w.get("fact_type") for w in warnings if w.get("code") == "conflicting_fact"}
    available = {e.value for e in extractors_for_pages(doc.page_type for doc in documents)}
    coverage: dict[str, CategoryCoverage] = {}
    researched_at = run.completed_at
    for category, extractor in CATEGORY_EXTRACTOR.items():
        items = len(products) if category is Category.PRODUCTS else len(of(category))
        result = fact_coverage(
            category,
            items=items,
            page_available=extractor.value in available,
            extractor_failed=extractor.value in failed_extractors,
            conflicted=any(f.fact_type in conflicted_types for f in of(category)),
        )
        coverage[category.value] = _coverage(result, category, researched_at)
    for category, found in carried.items():
        coverage[category.value] = _coverage(
            Coverage(
                CoverageStatus.FOUND_VERIFIED,
                f"from research on {found.researched_at.date().isoformat()}",
                len(products) if category is Category.PRODUCTS else len(of(category)),
            ),
            category,
            found.researched_at,
        )
    jobs_summary = run.jobs_summary
    scans_failed = sum(
        1 for b in (jobs_summary or {}).get("boards", []) if b.get("outcome") == "failed"
    )
    coverage[Category.JOB_OPENINGS.value] = _coverage(
        openings_coverage(
            boards=len(boards),
            ingestion_ran=jobs_summary is not None,
            scans_failed=scans_failed,
            openings=len(openings) - len(from_careers_page),
            careers_page_openings=len(from_careers_page),
        ),
        Category.JOB_OPENINGS,
        researched_at,
    )

    home = next((doc for doc in documents if doc.page_type == "home"), None)
    name = next(
        (f.value.get("text") for f in overview if f.fact_type == FactType.COMPANY_NAME), None
    )
    return CompanyResearchDossier(
        schema_version=DOSSIER_SCHEMA_VERSION,
        run_id=run.id,
        domain=run.domain,
        status=ResearchRunStatus(run.status),
        requested_at=run.created_at,
        researched_at=researched_at,
        company_name=name,
        homepage_url=home.final_url if home else None,
        logo_url=(home.metadata_ or {}).get("icon") if home else None,
        overview=overview,
        products=products,
        leadership=leadership,
        engineering=of(Category.ENGINEERING),
        hiring=hiring,
        documents=[
            DossierDocument(
                url=doc.final_url,
                page_type=doc.page_type,
                title=doc.title,
                fetched_at=doc.fetched_at,
                acquired_via=str((doc.metadata_ or {}).get("acquired_via", "crawler")),
            )
            for doc in sorted(documents, key=lambda doc: (doc.depth, doc.final_url))
        ],
        coverage=coverage,
        partial_failures=_partial_failures(warnings, jobs_summary, run.crawl_summary),
        usage=_usage(summary, run.crawl_summary, jobs_summary),
    )


def _dossier_facts(
    fact_rows: list[tuple[StructuredFact, list[EvidenceExcerpt]]], url_of: dict[UUID, str]
) -> list[tuple[Category, DossierFact]]:
    facts: list[tuple[Category, DossierFact]] = []
    for fact, excerpts in fact_rows:
        try:
            category = FACT_CATEGORY[FactType(fact.fact_type)]
        except (ValueError, KeyError):
            continue
        facts.append(
            (
                category,
                DossierFact(
                    fact_type=fact.fact_type,
                    value=fact.value,
                    extractor=fact.extractor,
                    provider=fact.provider,
                    model=fact.model,
                    evidence=[
                        DossierEvidence(
                            source_url=url_of.get(excerpt.source_document_id, ""),
                            excerpt=excerpt.excerpt,
                        )
                        for excerpt in excerpts
                    ],
                ),
            )
        )

    return facts


def _coverage(result: Coverage, category: Category, researched_at: datetime | None):
    return CategoryCoverage(
        status=result.status.value,
        reason=result.reason,
        items=result.items,
        fresh_until=researched_at + CATEGORY_FRESHNESS[category] if researched_at else None,
    )


def _product(fact: DossierFact) -> DossierProduct:
    value = fact.value
    return DossierProduct(
        name=str(value.get("name", "")),
        description=value.get("description"),
        category=value.get("category"),
        url=value.get("url"),
        target_customer=value.get("target_customer"),
        evidence=fact.evidence,
    )


def _leader(fact: DossierFact) -> DossierLeader:
    return DossierLeader(
        name=str(fact.value.get("name", "")), title=fact.value.get("title"), evidence=fact.evidence
    )


def _partial_failures(
    warnings: list[dict[str, Any]],
    jobs_summary: dict[str, Any] | None,
    crawl: dict[str, Any] | None = None,
) -> list[PartialFailure]:
    failures: dict[tuple[str, str], PartialFailure] = {}
    for warning in warnings:
        code = warning.get("code")
        if code in _FAILURE_MESSAGES:
            stage = (
                f"extraction:{warning.get('extractor')}"
                if warning.get("extractor")
                else "extraction"
            )
            failures.setdefault(
                (stage, code),
                PartialFailure(stage=stage, code=code, message=_FAILURE_MESSAGES[code]),
            )
    for board in (jobs_summary or {}).get("boards", []):
        if board.get("outcome") == "failed" or board.get("persistence") == "persist_failed":
            stage = f"jobs:{board.get('provider')}"
            code = board.get("reason") or board.get("persistence_error") or "scan_failed"
            failures.setdefault(
                (stage, code),
                PartialFailure(stage=stage, code=code, message="a job board could not be read"),
            )
    gap_fill = _gap_fill_failure((crawl or {}).get("augmentation"))
    if gap_fill is not None:
        failures.setdefault((gap_fill.stage, gap_fill.code), gap_fill)
    return list(failures.values())


def _gap_fill_failure(augmentation: dict[str, Any] | None) -> PartialFailure | None:
    """Olostep gap-fill lookups that failed. Pages skipped on purpose (robots,
    budget) are harmless and only show in the usage counters."""
    failed = (augmentation or {}).get("failures") or 0
    if not failed:
        return None
    return PartialFailure(
        stage="augmentation:olostep",
        code="gap_fill_failed",
        message=f"{failed} outside web lookup{'s' if failed != 1 else ''} failed",
    )


def _usage(
    extraction: dict[str, Any], crawl: dict[str, Any] | None, jobs: dict[str, Any] | None
) -> list[ProviderUsage]:
    usage: list[ProviderUsage] = []
    stats = extraction.get("stats") or {}
    if stats:
        usage.append(
            ProviderUsage(
                provider="llm",
                operation="extraction",
                requests=stats.get("llm_calls", 0),
                retries=stats.get("llm_retries"),
                input_tokens=stats.get("input_tokens"),
                output_tokens=stats.get("output_tokens"),
                source=stats.get("usage_source", "task_results"),
            )
        )
    crawl_stats = (crawl or {}).get("stats") or {}
    if crawl_stats:
        usage.append(
            ProviderUsage(
                provider="crawler",
                operation="fetch",
                requests=crawl_stats.get("requests_made", 0),
            )
        )
    augmentation = (crawl or {}).get("augmentation")
    if augmentation:
        usage.append(
            ProviderUsage(
                provider="olostep",
                operation="gap_fill",
                requests=augmentation.get("calls", 0),
                max_requests=augmentation.get("max_calls"),
                cache_hits=augmentation.get("cache_hits"),
                failures=augmentation.get("failures"),
                searches=augmentation.get("searches"),
                scrapes=augmentation.get("scrapes"),
                refused_count=len(augmentation.get("refused") or []),
                source="provider_budget",
            )
        )
    if jobs:
        usage.append(
            ProviderUsage(
                provider="ats",
                operation="board_scan",
                requests=sum(b.get("requests_made", 0) for b in jobs.get("boards", [])),
            )
        )
    return usage
