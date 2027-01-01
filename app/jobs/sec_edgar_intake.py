"""Weekly cron: SEC EDGAR Form D intake. Does nothing unless
SEC_EDGAR_INTAKE_ENABLED, re-checked on every run. Its fixed job id keeps
it to one run at a time across workers."""

from __future__ import annotations

from typing import Any

from arq.cron import CronJob, cron

from app.core.settings import settings
from app.jobs.intake_runs import tracked
from app.jobs.register_common import API_POLICY, log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import sec_edgar_intake

JOB_ID = "sec-edgar-intake"
JOB_TIMEOUT_SECONDS = 300


@tracked(
    "sec_edgar",
    label="US SEC EDGAR (Form D)",
    group="Company registers",
    flag="sec_edgar_intake_enabled",
)
async def sec_edgar_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.sec_edgar_intake_enabled:
        return
    fetcher = SafeFetcher(API_POLICY, extra_headers={"User-Agent": settings.sec_edgar_user_agent})
    try:
        outcome = await sec_edgar_intake.run(
            fetcher=fetcher, policy=API_POLICY, store=store_entries
        )
    finally:
        await fetcher.aclose()
    log_outcome("sec_edgar_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        sec_edgar_intake_job,
        weekday={6},  # Sunday
        hour={3},
        minute={0},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
