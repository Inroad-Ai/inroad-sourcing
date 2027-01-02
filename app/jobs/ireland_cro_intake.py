"""Monthly cron: Ireland CRO intake. Does nothing unless
IRELAND_CRO_INTAKE_ENABLED, re-checked on every run."""

from __future__ import annotations

from typing import Any

from arq.cron import CronJob, cron

from app.core.settings import settings
from app.jobs.intake_runs import tracked
from app.jobs.register_common import API_POLICY, log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import ireland_cro_intake

JOB_ID = "ireland-cro-intake"
JOB_TIMEOUT_SECONDS = 1200


@tracked(
    "ireland_cro",
    label="Ireland CRO",
    group="Company registers",
    flag="ireland_cro_intake_enabled",
)
async def ireland_cro_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.ireland_cro_intake_enabled:
        return
    fetcher = SafeFetcher(API_POLICY)
    try:
        outcome = await ireland_cro_intake.run(
            fetcher=fetcher, policy=API_POLICY, store=store_entries
        )
    finally:
        await fetcher.aclose()
    log_outcome("ireland_cro_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        ireland_cro_intake_job,
        day={2},
        hour={4},
        minute={0},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
