"""arq job for the company-research run. Claims the run row, delegates the
actual research to CompanyResearchService, and records the outcome. The
job itself knows nothing about discovery/crawl/extraction internals - see
app/services/company_research.py and its sub-services for where that
logic actually lives.

CompanyResearchService.run() never touches Postgres - discovery, crawl,
and extraction (including every LLM call) happen entirely in memory, see
that module's docstring. This job is the only place that opens a DB
session for this run, and it does so twice: never while research is
running, and exactly once at the end to persist everything from this run
together in one short transaction (source_documents, structured_facts,
evidence_excerpts, extraction_summary, mark_completed) - so the run can
never end up 'completed' with any of those partially missing."""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import crawl_result as crawl_result_db
from app.db import discovery_result as discovery_result_db
from app.db import evidence_excerpt as evidence_excerpt_db
from app.db import extraction_result as extraction_result_db
from app.db import jobs_summary as jobs_summary_db
from app.db import research_run as research_run_db
from app.db import source_document as source_document_db
from app.db import structured_fact as structured_fact_db
from app.domain.website_discovery import DiscoveryFatalError
from app.jobs.job_scan_sink import PersistingJobScanSink
from app.llm.anthropic_provider import AnthropicProvider
from app.services.company_research import CompanyResearchService

logger = logging.getLogger(__name__)

# Kept short and generic deliberately: nothing internal (stack traces,
# connection strings) should ever reach this field, since it's exposed
# through the public status endpoint.
_UNEXPECTED_ERROR_CODE = "unexpected_error"
_UNEXPECTED_ERROR_MESSAGE = "The research job failed unexpectedly."
_DISCOVERY_FAILED_ERROR_CODE = "discovery_failed"
_DISCOVERY_FAILED_ERROR_MESSAGE = "Website discovery failed."


def _job_sink(run_id: UUID, domain: str) -> PersistingJobScanSink | None:
    if not settings.job_ingestion_enabled:
        return None
    # Resolved at call time (not bound at import) so tests can substitute the
    # module's async_session_factory.
    return PersistingJobScanSink(
        session_factory=lambda: async_session_factory(), research_run_id=run_id, domain=domain
    )


def _jobs_summary_of(service: CompanyResearchService | None) -> dict[str, Any] | None:
    return jobs_summary_db.to_dict(service.jobs_result if service is not None else None)


async def research_company(ctx: dict[str, Any], run_id: str) -> None:
    """Takes the research_runs id the service already created, not a bare
    domain - an arq retry or redelivery of this exact job resumes/no-ops
    against the same row instead of running the work twice, see
    claim_run."""
    run_uuid = UUID(run_id)
    async with async_session_factory() as db:
        claimed = await research_run_db.claim_run(db, run_id=run_uuid)
        if not claimed:
            # Already running/completed/failed: a retried or redelivered
            # invocation, not a new request. No-op rather than restarting
            # it blindly - the run's current state is left exactly as is.
            logger.info(
                "research.duplicate_delivery_ignored",
                extra={"extra_fields": {"sourcing_run_id": run_id}},
            )
            return

        run = await research_run_db.get_by_id(db, run_id=run_uuid)
        assert run is not None  # claim_run just succeeded against this row

        logger.info(
            "research.started",
            extra={"extra_fields": {"sourcing_run_id": run_id, "domain": run.domain}},
        )

        # Bound before the try so the failure paths can still report whatever
        # job ingestion committed before the failure.
        service: CompanyResearchService | None = None
        try:
            service = CompanyResearchService(
                provider=AnthropicProvider(),
                research_run_id=run_uuid,
                job_sink=_job_sink(run_uuid, run.domain),
            )
            result = await service.run(run.domain)
        except DiscoveryFatalError:
            logger.exception(
                "research.failed",
                extra={"extra_fields": {"sourcing_run_id": run_id, "domain": run.domain}},
            )
            # A poisoned transaction from the failure above could make
            # writing through `db` raise PendingRollbackError and mask the
            # real error, leaving the run stuck in "running" forever. A
            # fresh session guarantees a clean connection to record the
            # failure.
            async with async_session_factory() as failure_db:
                await research_run_db.mark_failed(
                    failure_db,
                    run_id=run_uuid,
                    error_code=_DISCOVERY_FAILED_ERROR_CODE,
                    error_message=_DISCOVERY_FAILED_ERROR_MESSAGE,
                    jobs_summary=_jobs_summary_of(service),
                )
            raise
        except Exception:
            logger.exception(
                "research.failed",
                extra={"extra_fields": {"sourcing_run_id": run_id, "domain": run.domain}},
            )
            async with async_session_factory() as failure_db:
                await research_run_db.mark_failed(
                    failure_db,
                    run_id=run_uuid,
                    error_code=_UNEXPECTED_ERROR_CODE,
                    error_message=_UNEXPECTED_ERROR_MESSAGE,
                    jobs_summary=_jobs_summary_of(service),
                )
            raise
        else:
            await source_document_db.bulk_insert(
                db,
                research_run_id=run_uuid,
                documents=result.crawl.documents,
                document_ids=result.extraction.document_ids,
            )
            fact_rows = await structured_fact_db.bulk_insert(
                db, research_run_id=run_uuid, facts=result.extraction.facts
            )
            await evidence_excerpt_db.bulk_insert(
                db, facts=result.extraction.facts, fact_rows=fact_rows
            )
            await research_run_db.mark_completed(
                db,
                run_id=run_uuid,
                discovery_result=discovery_result_db.to_dict(result.discovery),
                crawl_summary=crawl_result_db.to_summary_dict(result.crawl),
                extraction_summary=extraction_result_db.to_summary_dict(result.extraction),
                jobs_summary=jobs_summary_db.to_dict(result.jobs),
            )
            logger.info(
                "research.completed",
                extra={
                    "extra_fields": {
                        "sourcing_run_id": run_id,
                        "domain": run.domain,
                        "documents": len(result.crawl.documents),
                        "facts": len(result.extraction.facts),
                    }
                },
            )
