"""arq cron job for the funding index (app/services/funding_index.py).
Every 30 minutes; does nothing unless FUNDING_INDEX_ENABLED is set, checked
on every run. Fixed job id: one run at a time. Every write is safe to
repeat."""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from arq import cron
from arq.cron import CronJob

from app.core import intake_log
from app.core.logging import exception_fields
from app.core.settings import settings
from app.jobs.intake_runs import failure_code, tracked
from app.services import funding_index

logger = logging.getLogger(__name__)

JOB_ID = "refresh-funding-index"
CRON_MINUTES = {11, 41}
JOB_TIMEOUT_SECONDS = 600


@tracked(
    "funding_index",
    label="Funding rounds",
    group="Funding and investors",
    flag="funding_index_enabled",
)
async def refresh_funding_index(ctx: dict[str, Any]) -> None:
    if not settings.funding_index_enabled:
        logger.info("funding.index_disabled")
        return
    try:
        report = await funding_index.refresh()
    except Exception as exc:  # noqa: BLE001 - logged without its message; the next run retries
        logger.error("funding.index_failed", extra={"extra_fields": exception_fields(exc)})
        intake_log.report(reason=failure_code(exc))
        return
    intake_log.report(read=report.read, stored=report.rounds_touched)
    logger.info("funding.index", extra={"extra_fields": asdict(report)})


def cron_job() -> CronJob:
    return cron(
        refresh_funding_index,
        minute=CRON_MINUTES,
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
