"""arq cron job for Hacker News job stories. Every 3 hours; does nothing unless
HN_JOB_INTAKE_ENABLED is set,
checked on every run. One run at a time: fixed job id, timeout far below
the interval, and every write is safe to repeat."""

from __future__ import annotations

import logging
from typing import Any

from arq import cron
from arq.cron import CronJob

from app.core import intake_log
from app.core.logging import exception_fields
from app.core.settings import settings
from app.domain.signal_policy import DEFAULT_HN_POLICY
from app.jobs.intake_runs import REPORTED, failure_code, tracked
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


@tracked(
    "hn_jobs",
    label="Hacker News: job posts",
    group="Hacker News",
    flag="hn_job_intake_enabled",
)
async def intake_hn_jobs(ctx: dict[str, Any]) -> None:
    if not settings.hn_job_intake_enabled:
        logger.info("signals.hn.job_intake_disabled")
        return
    try:
        result = await build_intake().run()
    except Exception as exc:  # noqa: BLE001 - logged without its message; the next run retries
        logger.error("signals.hn.job_intake_failed", extra={"extra_fields": exception_fields(exc)})
        intake_log.report(reason=failure_code(exc))
        return
    if result is not None and result.outcome is not None:
        intake_log.report(
            status=REPORTED[result.outcome],
            reason=result.failure_code,
            requests=result.requests_made,
            read=result.read,
            matched=result.decisions.get("resolved", 0),
            signals=result.signals,
        )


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
