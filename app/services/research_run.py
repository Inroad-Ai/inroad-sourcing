"""Business logic for the company-research run: normalizing input,
enforcing idempotency, creating the run, and dispatching the arq job.
db/research_run.py owns persistence; this module owns the behavior around
it. Pipelines/crawling do not exist yet - the job this dispatches is a
placeholder that only proves the lifecycle (see app/jobs/research_company.py)."""

from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.redis import get_redis_pool
from app.db import research_run as research_run_db
from app.models.research_run import ResearchRun
from app.schemas.extraction import ExtractionSummarySchema
from app.schemas.jobs import JobsSummarySchema
from app.schemas.research_run import CompanyResearchResult, ResearchRunError, ResearchRunStatus
from app.schemas.website_crawl import CrawlSummarySchema
from app.schemas.website_discovery import WebsiteDiscoveryResultSchema
from app.utils.domain import is_valid_domain, normalize_domain

logger = logging.getLogger(__name__)

_RUN_NOT_FOUND = AppError("research_run_not_found", "Research run not found", status_code=404)


async def start_research_run(
    db: AsyncSession, *, domain: str, request_id: str
) -> CompanyResearchResult:
    normalized = normalize_domain(domain)
    if not is_valid_domain(normalized):
        raise AppError(
            "invalid_domain",
            f"Not a usable domain: {domain!r}",
            status_code=422,
        )

    run, created = await research_run_db.create_or_get_existing(
        db, request_id=request_id, domain=normalized
    )

    if not created:
        if run.domain != normalized:
            # Same request_id, different domain: the caller is either
            # retrying with different input or reusing an id by mistake.
            # Treating this as silently returning the first run would hide
            # a caller bug behind a confusing result for the second domain.
            raise AppError(
                "request_id_conflict",
                f"request_id {request_id!r} is already associated with domain "
                f"{run.domain!r}, not {normalized!r}",
                status_code=409,
            )
        logger.info(
            "research.accepted",
            extra={
                "extra_fields": {
                    "sourcing_run_id": str(run.id),
                    "request_id": request_id,
                    "domain": normalized,
                    "deduplicated": True,
                }
            },
        )
        return _to_result(run)

    logger.info(
        "research.accepted",
        extra={
            "extra_fields": {
                "sourcing_run_id": str(run.id),
                "request_id": request_id,
                "domain": normalized,
                "deduplicated": False,
            }
        },
    )

    try:
        await get_redis_pool().enqueue_job("research_company", str(run.id))
    except Exception:
        # The row already exists in "pending" with no job ever enqueued to
        # move it forward - left alone it would sit pending forever with no
        # explanation. Marking it failed immediately makes the dispatch
        # failure visible to the caller through the same status endpoint,
        # instead of silently stalling.
        logger.exception(
            "research.dispatch_failed",
            extra={
                "extra_fields": {
                    "sourcing_run_id": str(run.id),
                    "request_id": request_id,
                    "domain": normalized,
                }
            },
        )
        await research_run_db.mark_failed(
            db,
            run_id=run.id,
            error_code="dispatch_failed",
            error_message="Could not enqueue the research job",
        )
        refreshed = await research_run_db.get_by_id(db, run_id=run.id)
        assert refreshed is not None
        return _to_result(refreshed)

    return _to_result(run)


async def get_research_run(db: AsyncSession, *, run_id: UUID) -> CompanyResearchResult:
    run = await research_run_db.get_by_id(db, run_id=run_id)
    if run is None:
        raise _RUN_NOT_FOUND
    return _to_result(run)


def _to_result(run: ResearchRun) -> CompanyResearchResult:
    error = None
    if run.error_code is not None:
        error = ResearchRunError(code=run.error_code, message=run.error_message or "")
    discovery = None
    if run.discovery_result is not None:
        discovery = WebsiteDiscoveryResultSchema.model_validate(run.discovery_result)
    crawl = None
    if run.crawl_summary is not None:
        crawl = CrawlSummarySchema.model_validate(run.crawl_summary)
    extraction = None
    if run.extraction_summary is not None:
        extraction = ExtractionSummarySchema.model_validate(run.extraction_summary)
    jobs = None
    if run.jobs_summary is not None:
        jobs = JobsSummarySchema.model_validate(run.jobs_summary)
    return CompanyResearchResult(
        id=run.id,
        request_id=run.request_id,
        domain=run.domain,
        status=ResearchRunStatus(run.status),
        created_at=run.created_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
        error=error,
        discovery=discovery,
        crawl=crawl,
        extraction=extraction,
        jobs=jobs,
    )
