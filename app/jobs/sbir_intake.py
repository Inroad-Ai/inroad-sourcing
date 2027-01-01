"""Weekly cron: SBIR/STTR award intake. Does nothing unless
SBIR_INTAKE_ENABLED, re-checked on every run. Its fixed job id keeps it to
one run at a time across workers."""

from __future__ import annotations

from typing import Any

from arq.cron import CronJob, cron

from app.core.settings import settings
from app.jobs.intake_runs import tracked
from app.jobs.register_common import API_POLICY, log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import sbir_intake

JOB_ID = "sbir-intake"
JOB_TIMEOUT_SECONDS = 300


@tracked("sbir", label="US SBIR grants", group="Company registers", flag="sbir_intake_enabled")
async def sbir_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.sbir_intake_enabled:
        return
    fetcher = SafeFetcher(API_POLICY)
    try:
        outcome = await sbir_intake.run(fetcher=fetcher, policy=API_POLICY, store=store_entries)
    finally:
        await fetcher.aclose()
    log_outcome("sbir_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        sbir_intake_job,
        weekday={2},  # Wednesday
        hour={4},
        minute={0},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
