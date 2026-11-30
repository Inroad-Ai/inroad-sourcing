"""Business logic for the company-research run: validating the target,
per-caller idempotency and ownership, creating and retrying runs, and
dispatching the arq job. db/research_run.py owns persistence; this module
owns the behavior around it."""

from __future__ import annotations

import logging
from datetime import timedelta
from enum import StrEnum
from uuid import UUID

from arq import ArqRedis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.caller_quota import (
    CallerQuota,
    QuotaExceededError,
    QuotaLimit,
    QuotaUnavailableError,
)
from app.core.errors import AppError
from app.core.redis import get_redis_pool
from app.core.service_auth import ServiceCaller
from app.core.settings import settings
from app.db import research_run as research_run_db
from app.db import source_document as source_document_db
from app.db import structured_fact as structured_fact_db
from app.domain.research_outcomes import (
    MAX_ATTEMPTS,
    RESEARCH_JOB_NAME,
    RETRYABLE_ERROR_CODES,
    research_job_id,
)
from app.models.research_run import ResearchRun
from app.schemas.extraction import ExtractionSummarySchema
from app.schemas.jobs import JobsSummarySchema
from app.schemas.research_run import (
    CompanyResearchResult,
    CompanyResearchResults,
    ResearchEvidence,
    ResearchFact,
    ResearchRunError,
    ResearchRunStatus,
    ResearchSourceDocument,
)
from app.schemas.website_crawl import CrawlSummarySchema
from app.schemas.website_discovery import WebsiteDiscoveryResultSchema
from app.utils.domain import research_target

logger = logging.getLogger(__name__)

_RUN_NOT_FOUND = AppError("research_run_not_found", "Research run not found", status_code=404)
_QUOTA_UNAVAILABLE = AppError(
    "quota_unavailable", "Request quotas cannot be checked right now.", status_code=503
)


class ResearchQuotaBucket(StrEnum):
    # Prefixed so a research window never shares a counter with people's.
    RUN_CREATE = "research_run_create"
    RUN_STATUS = "research_run_status"


def quota_limit(bucket: ResearchQuotaBucket) -> QuotaLimit:
    if bucket is ResearchQuotaBucket.RUN_CREATE:
        return QuotaLimit(
            bucket.value, settings.research_quota_run_requests_per_hour, timedelta(hours=1)
        )
    return QuotaLimit(
        bucket.value, settings.research_quota_status_requests_per_minute, timedelta(minutes=1)
    )


async def enforce_quota(
    quota: CallerQuota | None, bucket: ResearchQuotaBucket, caller: ServiceCaller
) -> None:
    """Per authenticated service. No backend, or no answer from it, refuses."""
    if quota is None:
        raise _QUOTA_UNAVAILABLE
    try:
        await quota.consume(quota_limit(bucket), caller.service)
    except QuotaUnavailableError:
        raise _QUOTA_UNAVAILABLE from None
    except QuotaExceededError as exc:
        logger.warning(
            "research.quota.exceeded",
            extra={"extra_fields": {"service_caller": caller.service, "bucket": bucket.value}},
        )
        raise AppError(
            "quota_exceeded",
            "Request quota exceeded for this service.",
            status_code=429,
            details={"retry_after_seconds": exc.retry_after_seconds},
        ) from None


# A pending or running run older than this is likely lost (the sweep fails
# pending runs as dispatch_lost after 30 minutes): never reused.
IN_FLIGHT_REUSE_WINDOW = timedelta(minutes=30)

_INVALID_DOMAIN = AppError("invalid_domain", "Not a usable public company domain.", status_code=422)
_RESULTS_NOT_READY = AppError(
    "research_results_not_ready", "Results exist only for a completed run.", status_code=409
)
_NOT_RETRYABLE = AppError(
    "run_not_retryable",
    "Only a run that failed for a retryable reason, with attempts left, can be retried.",
    status_code=409,
)


async def start_research_run(
    db: AsyncSession,
    *,
    caller: ServiceCaller,
    domain: str,
    request_id: str,
    max_age_seconds: int | None = None,
    redis: ArqRedis | None = None,
) -> CompanyResearchResult:
    """`redis`: the queue to enqueue on; a worker passes its own, as it has
    no shared pool. `caller` is the verified A-03 identity; nothing in the request body
    can name a different owner. Idempotent per (caller, request_id). With
    `max_age_seconds`, a fresh or in-flight run of the caller's for the same
    domain is returned instead of starting another (`reused=True`)."""
    normalized = research_target(domain)
    if normalized is None:
        # Not echoed: a refused target can carry credentials.
        raise _INVALID_DOMAIN

    if max_age_seconds is not None:
        run, created, reused = await research_run_db.create_or_reuse(
            db,
            caller_service=caller.service,
            request_id=request_id,
            domain=normalized,
            completed_within=timedelta(seconds=max_age_seconds),
            in_flight_within=IN_FLIGHT_REUSE_WINDOW,
        )
        if reused:
            logger.info(
                "research.reused",
                extra={
                    "extra_fields": {
                        "sourcing_run_id": str(run.id),
                        "service_caller": caller.service,
                        "request_id": request_id,
                        "domain": normalized,
                        "reused_status": run.status,
                    }
                },
            )
            return _to_result(run).model_copy(update={"reused": True})
    else:
        run, created = await research_run_db.create_or_get_existing(
            db, caller_service=caller.service, request_id=request_id, domain=normalized
        )
    fields = {
        "sourcing_run_id": str(run.id),
        "service_caller": caller.service,
        "request_id": request_id,
        "domain": normalized,
    }
    if not created:
        if run.domain != normalized:
            # Same request_id, different domain: the caller is either
            # retrying with different input or reusing an id by mistake.
            raise AppError(
                "request_id_conflict",
                f"request_id {request_id!r} is already associated with a different domain",
                status_code=409,
            )
        logger.info("research.accepted", extra={"extra_fields": {**fields, "deduplicated": True}})
        return _to_result(run)

    logger.info("research.accepted", extra={"extra_fields": {**fields, "deduplicated": False}})
    return _to_result(await _dispatch(db, run, redis))


async def get_research_run(
    db: AsyncSession, *, caller: ServiceCaller, run_id: UUID
) -> CompanyResearchResult:
    run = await research_run_db.get_for_caller(db, caller_service=caller.service, run_id=run_id)
    if run is None:
        raise _RUN_NOT_FOUND
    return _to_result(run)


async def get_research_results(
    db: AsyncSession, *, caller: ServiceCaller, run_id: UUID
) -> CompanyResearchResults:
    """The caller's own completed run: its documents, facts and evidence.
    Another caller's run is 404, like a missing one."""
    run = await research_run_db.get_for_caller(db, caller_service=caller.service, run_id=run_id)
    if run is None:
        raise _RUN_NOT_FOUND
    if run.status != "completed":
        raise _RESULTS_NOT_READY
    documents = await source_document_db.get_by_research_run_id(db, research_run_id=run.id)
    url_of = {doc.id: doc.final_url for doc in documents}
    facts = await structured_fact_db.list_with_evidence(db, research_run_id=run.id)
    return CompanyResearchResults(
        run_id=run.id,
        domain=run.domain,
        status=ResearchRunStatus(run.status),
        completed_at=run.completed_at,
        documents=[
            ResearchSourceDocument(
                id=doc.id,
                url=doc.final_url,
                page_type=doc.page_type,
                title=doc.title,
                fetched_at=doc.fetched_at,
                acquired_via=str((doc.metadata_ or {}).get("acquired_via", "crawler")),
            )
            for doc in sorted(documents, key=lambda doc: (doc.depth, doc.final_url))
        ],
        facts=[
            ResearchFact(
                id=fact.id,
                fact_type=fact.fact_type,
                identity_key=fact.identity_key,
                value=fact.value,
                extractor=fact.extractor,
                provider=fact.provider,
                model=fact.model,
                evidence=[
                    ResearchEvidence(
                        source_document_id=excerpt.source_document_id,
                        source_url=url_of.get(excerpt.source_document_id, ""),
                        excerpt=excerpt.excerpt,
                        start_offset=excerpt.start_offset,
                        end_offset=excerpt.end_offset,
                    )
                    for excerpt in excerpts
                ],
            )
            for fact, excerpts in facts
        ],
    )


async def retry_research_run(
    db: AsyncSession, *, caller: ServiceCaller, run_id: UUID
) -> CompanyResearchResult:
    """Re-offers the caller's own failed run, keeping its id and request_id.
    Another caller's run is 404; a run that is not failed for a retryable
    reason, or has used every attempt, is 409. A run already pending or
    running is returned as is."""
    run = await research_run_db.get_for_caller(db, caller_service=caller.service, run_id=run_id)
    if run is None:
        raise _RUN_NOT_FOUND
    if run.status in ("pending", "running"):
        return _to_result(run)
    reset = await research_run_db.reset_for_retry(
        db,
        caller_service=caller.service,
        run_id=run_id,
        retryable=RETRYABLE_ERROR_CODES,
        max_attempts=MAX_ATTEMPTS,
    )
    if reset is None:
        current = await research_run_db.get_for_caller(
            db, caller_service=caller.service, run_id=run_id
        )
        if current is not None and current.status in ("pending", "running"):
            return _to_result(current)  # a concurrent retry got there first
        raise _NOT_RETRYABLE
    logger.info(
        "research.retry_accepted",
        extra={"extra_fields": {"sourcing_run_id": str(run_id), "attempt": reset.attempt}},
    )
    return _to_result(await _dispatch(db, reset))


async def _dispatch(
    db: AsyncSession, run: ResearchRun, redis: ArqRedis | None = None
) -> ResearchRun:
    """The run is committed before the job exists, so a worker can never see
    a job for a run that is not there. If the enqueue fails the run is
    failed `dispatch_failed` (retryable); if even that write fails, the
    sweep fails it `dispatch_lost` once it has sat pending too long. A job
    whose run was already failed finds nothing to claim."""
    run_id, attempt = run.id, run.attempt
    try:
        await (redis or get_redis_pool()).enqueue_job(
            RESEARCH_JOB_NAME, str(run_id), _job_id=research_job_id(run_id, attempt)
        )
    except Exception:
        logger.exception(
            "research.dispatch_failed", extra={"extra_fields": {"sourcing_run_id": str(run_id)}}
        )
        await research_run_db.mark_dispatch_failed(db, run_id=run_id)
    refreshed = await research_run_db.get_by_id(db, run_id=run_id)
    assert refreshed is not None
    return refreshed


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
        progress=run.progress,
        error=error,
        discovery=discovery,
        crawl=crawl,
        extraction=extraction,
        jobs=jobs,
    )
