"""arq cron job for Hacker News job stories (DESIGN.md section 19, "Job
stories"). Every 3 hours; does nothing unless HN_JOB_INTAKE_ENABLED is set,
checked on every run. One run at a time: fixed job id, timeout far below
the interval, and every write is safe to repeat."""

from __future__ import annotations

import logging
from typing import Any

from arq import cron
from arq.cron import CronJob

from app.core.logging import exception_fields
from app.core.settings import settings
from app.domain.signal_policy import DEFAULT_HN_POLICY
from app.services.hn_client import HnClient
from app.services.hn_ingest import HnPostRecorder
from app.services.hn_job_intake import HnJobIntake
from app.services.identity_matcher import SiteNameMatcher

logger = logging.getLogger(__name__)

JOB_ID = "hn-job-intake"
INTERVAL_HOURS = 3
# Off the thread intake's minute (17) and the other crons'.
CRON_MINUTE = 47
JOB_TIMEOUT_SECONDS = int(
    DEFAULT_HN_POLICY.deadline_seconds + DEFAULT_HN_POLICY.match_deadline_seconds + 120
)


async def intake_hn_jobs(ctx: dict[str, Any]) -> None:
    if not settings.hn_job_intake_enabled:
        logger.info("signals.hn.job_intake_disabled")
        return
    try:
        await build_intake().run()
    except Exception as exc:  # noqa: BLE001 - logged without its message; the next run retries
        logger.error("signals.hn.job_intake_failed", extra={"extra_fields": exception_fields(exc)})


def cron_job() -> CronJob:
    return cron(
        intake_hn_jobs,
        hour=set(range(0, 24, INTERVAL_HOURS)),
        minute=CRON_MINUTE,
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )


def build_intake() -> HnJobIntake:
    return HnJobIntake(client=HnClient(), recorder=HnPostRecorder(matcher=SiteNameMatcher()))
