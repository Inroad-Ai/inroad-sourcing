"""arq job for the company-research run. Deliberately does no research -
proves request -> run -> queue -> worker -> status lifecycle only. Claims
the run row, does placeholder work, marks it completed; any exception
marks it failed instead. Real crawling/scraping/extraction is a future PR,
not this one."""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from app.core.database import async_session_factory
from app.db import research_run as research_run_db

logger = logging.getLogger(__name__)

# Kept short and generic deliberately: nothing internal (stack traces,
# connection strings) should ever reach this field, since it's exposed
# through the public status endpoint.
_UNEXPECTED_ERROR_CODE = "unexpected_error"
_UNEXPECTED_ERROR_MESSAGE = "The research job failed unexpectedly."


async def research_company(ctx: dict[str, Any], run_id: str) -> None:
    """Takes the research_runs id the service already created, not a bare
    domain - an arq retry or redelivery of this exact job resumes/no-ops
    against the same row instead of running the placeholder twice, see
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

        logger.info(
            "research.started",
            extra={"extra_fields": {"sourcing_run_id": run_id}},
        )

        try:
            await _do_placeholder_work()
        except Exception:
            logger.exception(
                "research.failed",
                extra={"extra_fields": {"sourcing_run_id": run_id}},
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
                    error_code=_UNEXPECTED_ERROR_CODE,
                    error_message=_UNEXPECTED_ERROR_MESSAGE,
                )
            raise
        else:
            await research_run_db.mark_completed(db, run_id=run_uuid)
            logger.info(
                "research.completed",
                extra={"extra_fields": {"sourcing_run_id": run_id}},
            )


async def _do_placeholder_work() -> None:
    """Stands in for the real research pipeline (crawling, ATS discovery,
    extraction, etc), none of which exists yet. Proves the job executes
    between claim and completion - nothing more."""
