"""arq cron job for the Hacker News hiring intake.
Every 3 hours; does nothing unless HN_INTAKE_ENABLED is set, checked on
every run, so turning the flag off stops the next run without a deploy.

One run at a time: the cron has a fixed job id, so arq will not enqueue it
while a previous run is queued or running, and the job's timeout is far
shorter than the interval. Everything a run writes is safe to repeat, so a
run started by hand alongside it only repeats work."""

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
from app.services.hn_intake import HnIntake
from app.services.identity_matcher import SiteNameMatcher

logger = logging.getLogger(__name__)

JOB_ID = "hn-hiring-intake"
INTERVAL_HOURS = 3
# Past the hour so a run lands soon after the thread appears (15:00 UTC on
# the first weekday of the month), and off the minutes other crons use.
CRON_MINUTE = 17
# Reading (its own deadline) plus matching (its own deadline) plus the
# database work around them.
JOB_TIMEOUT_SECONDS = int(
    DEFAULT_HN_POLICY.deadline_seconds + DEFAULT_HN_POLICY.match_deadline_seconds + 120
)


@tracked(
    "hn_hiring",
    label="Hacker News: Who is hiring",
    group="Hacker News",
    flag="hn_intake_enabled",
)
async def intake_hn_hiring(ctx: dict[str, Any]) -> None:
    if not settings.hn_intake_enabled:
        logger.info("signals.hn.intake_disabled")
        return
    try:
        result = await build_intake().run()
    except Exception as exc:  # noqa: BLE001 - logged without its message; the next run retries
        logger.error("signals.hn.intake_failed", extra={"extra_fields": exception_fields(exc)})
        intake_log.report(reason=failure_code(exc))
        return
    if result is not None and result.outcome is not None:
        intake_log.report(
            status=REPORTED[result.outcome],
            reason=result.failure_code,
            requests=result.requests_made,
            read=result.posts_read,
            matched=result.resolved,
            signals=result.signals,
        )


def cron_job() -> CronJob:
    """The schedule, shared by the production and local workers so neither
    can drift from the other - above all the fixed job id."""
    return cron(
        intake_hn_hiring,
        hour=set(range(0, 24, INTERVAL_HOURS)),
        minute=CRON_MINUTE,
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )


def build_intake() -> HnIntake:
    return HnIntake(client=HnClient(), recorder=HnPostRecorder(matcher=SiteNameMatcher()))
