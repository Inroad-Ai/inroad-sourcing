"""arq job for the company-research run. Claims the run row, delegates the
actual research to CompanyResearchService, and records the outcome. The
job itself knows nothing about discovery internals - see
app/services/company_research.py and app/services/website_discovery.py for
where that logic actually lives."""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from app.core.database import async_session_factory
from app.db import crawl_result as crawl_result_db
from app.db import discovery_result as discovery_result_db
from app.db import research_run as research_run_db
from app.db import source_document as source_document_db
from app.domain.website_discovery import DiscoveryFatalError
from app.services.company_research import CompanyResearchService

logger = logging.getLogger(__name__)

# Kept short and generic deliberately: nothing internal (stack traces,
# connection strings) should ever reach this field, since it's exposed
# through the public status endpoint.
_UNEXPECTED_ERROR_CODE = "unexpected_error"
_UNEXPECTED_ERROR_MESSAGE = "The research job failed unexpectedly."
_DISCOVERY_FAILED_ERROR_CODE = "discovery_failed"
_DISCOVERY_FAILED_ERROR_MESSAGE = "Website discovery failed."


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

        try:
            result = await CompanyResearchService().run(run.domain)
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
                )
            raise
        else:
            await source_document_db.bulk_insert(
                db, research_run_id=run_uuid, documents=result.crawl.documents
            )
            await research_run_db.mark_completed(
                db,
                run_id=run_uuid,
                discovery_result=discovery_result_db.to_dict(result.discovery),
                crawl_summary=crawl_result_db.to_summary_dict(result.crawl),
            )
            logger.info(
                "research.completed",
                extra={
                    "extra_fields": {
                        "sourcing_run_id": run_id,
                        "domain": run.domain,
                        "documents": len(result.crawl.documents),
                    }
                },
            )
