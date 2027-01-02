"""Weekly cron: Y Combinator directory intake. Does nothing unless
YC_INTAKE_ENABLED, re-checked on every run. A full sync (every batch) runs
while the table holds few YC leads and on the first Wednesday of each month,
which also refreshes statuses; other weeks read only the newest batches."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from arq.cron import CronJob, cron

from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import register_discoveries as register_db
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.jobs.intake_runs import tracked
from app.jobs.register_common import API_POLICY, log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import yc_intake

JOB_ID = "yc-intake"
JOB_TIMEOUT_SECONDS = 900
FULL_SYNC_BELOW = 1000
YC_POLICY: JobBoardPolicy = replace(API_POLICY, max_total_requests=120)


async def _refresh(entries: list[RegisterEntry]) -> int:
    async with async_session_factory() as db:
        return await register_db.refresh_raw_data(db, entries)


async def _full_sync() -> bool:
    if datetime.now(UTC).day <= 7:
        return True
    async with async_session_factory() as db:
        return await register_db.count_source(db, RegisterSource.YC) < FULL_SYNC_BELOW


@tracked("yc", label="Y Combinator", group="Startup lists", flag="yc_intake_enabled")
async def yc_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.yc_intake_enabled:
        return
    fetcher = SafeFetcher(YC_POLICY)
    try:
        outcome = await yc_intake.run(
            fetcher=fetcher,
            policy=YC_POLICY,
            store=store_entries,
            refresh=_refresh,
            full_sync=await _full_sync(),
        )
    finally:
        await fetcher.aclose()
    log_outcome("yc_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        yc_intake_job,
        weekday={2},
        hour={3},
        minute={0},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
