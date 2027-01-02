"""Pieces shared by the register intake cron jobs."""

from __future__ import annotations

import logging
from dataclasses import replace

from app.core import intake_log
from app.core.database import async_session_factory
from app.db import register_discoveries as register_db
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, JobBoardPolicy
from app.domain.register_discovery import RegisterEntry
from app.services.register_intake import IntakeOutcome

logger = logging.getLogger(__name__)

# Paged JSON APIs: small bodies, but many requests.
API_POLICY: JobBoardPolicy = replace(
    DEFAULT_JOB_BOARD_POLICY,
    read_timeout_seconds=30.0,
    overall_timeout_seconds=900.0,
    max_total_requests=60,
)


async def store_entries(entries: list[RegisterEntry]) -> int:
    async with async_session_factory() as db:
        inserted = await register_db.insert_batch(db, entries)
        await db.commit()
    return inserted


def log_outcome(event: str, outcome: IntakeOutcome) -> None:
    intake_log.report(
        reason=intake_log.QUOTA_USED_UP if outcome.quota_exhausted and not outcome.failed else None,
        requests=outcome.requests,
        failed=outcome.failed,
        found=outcome.found,
        stored=outcome.stored,
    )
    logger.info(
        event,
        extra={
            "extra_fields": {
                "requests": outcome.requests,
                "failed": outcome.failed,
                "found": outcome.found,
                "stored": outcome.stored,
                "quota_exhausted": outcome.quota_exhausted,
            }
        },
    )
