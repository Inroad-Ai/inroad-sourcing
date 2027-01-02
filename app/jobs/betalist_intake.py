"""Daily cron: BetaList new-launch intake. Does nothing unless
BETALIST_INTAKE_ENABLED, re-checked on every run. Its fixed job id keeps it to
one run at a time across workers."""

from __future__ import annotations

from typing import Any

from arq.cron import CronJob, cron

from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import register_discoveries as register_db
from app.domain.register_discovery import RegisterSource
from app.jobs.intake_runs import tracked
from app.jobs.register_common import API_POLICY, log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import betalist_intake

JOB_ID = "betalist-intake"
JOB_TIMEOUT_SECONDS = 300


async def _known(slugs: list[str]) -> set[str]:
    async with async_session_factory() as db:
        return await register_db.existing_external_ids(db, RegisterSource.BETALIST, slugs)


@tracked("betalist", label="BetaList", group="Startup lists", flag="betalist_intake_enabled")
async def betalist_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.betalist_intake_enabled:
        return
    fetcher = SafeFetcher(API_POLICY)
    try:
        outcome = await betalist_intake.run(
            fetcher=fetcher, policy=API_POLICY, store=store_entries, known=_known
        )
    finally:
        await fetcher.aclose()
    log_outcome("betalist_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        betalist_intake_job,
        hour={5},
        minute={0},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
