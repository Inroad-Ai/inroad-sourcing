"""Monthly cron: Singapore ACRA intake. Does nothing unless
SINGAPORE_ACRA_INTAKE_ENABLED, re-checked on every run."""

from __future__ import annotations

from typing import Any

from arq.cron import CronJob, cron

from app.core.settings import settings
from app.jobs.intake_runs import tracked
from app.jobs.register_common import API_POLICY, log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import singapore_acra_intake

JOB_ID = "singapore-acra-intake"
JOB_TIMEOUT_SECONDS = 1200


@tracked(
    "singapore_acra",
    label="Singapore ACRA",
    group="Company registers",
    flag="singapore_acra_intake_enabled",
)
async def singapore_acra_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.singapore_acra_intake_enabled:
        return
    fetcher = SafeFetcher(API_POLICY)
    try:
        outcome = await singapore_acra_intake.run(
            fetcher=fetcher, policy=API_POLICY, store=store_entries
        )
    finally:
        await fetcher.aclose()
    log_outcome("singapore_acra_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        singapore_acra_intake_job,
        day={3},
        hour={4},
        minute={30},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
