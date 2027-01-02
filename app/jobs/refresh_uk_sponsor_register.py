"""Daily cron that keeps the UK register of licensed sponsors current.
Does nothing unless UK_SPONSOR_REGISTER_ENABLED, re-checked on every run.
Its fixed job id keeps it to one run at a time across workers."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date
from typing import Any

from arq.cron import CronJob, cron

from app.core import intake_log
from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import uk_sponsors as uk_sponsors_db
from app.discovery.uk_sponsor_register import SponsorRow
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, JobBoardPolicy
from app.jobs.intake_runs import tracked
from app.net.fetcher import SafeFetcher
from app.services import uk_sponsor_register

logger = logging.getLogger(__name__)

JOB_ID = "refresh-uk-sponsor-register"
JOB_TIMEOUT_SECONDS = 300
# The CSV is about 11 MB (2026-10-30); room to grow.
POLICY: JobBoardPolicy = replace(
    DEFAULT_JOB_BOARD_POLICY,
    max_response_bytes=40 * 1024 * 1024,
    max_decompressed_bytes=60 * 1024 * 1024,
    read_timeout_seconds=60.0,
    overall_timeout_seconds=240.0,
    max_total_requests=4,
)


async def _store(rows: list[SponsorRow], register_date: date | None) -> None:
    async with async_session_factory() as db:
        await uk_sponsors_db.replace_register(db, rows=rows, register_date=register_date)
        await db.commit()


@tracked(
    "uk_sponsors",
    label="UK visa sponsors",
    group="Company registers",
    flag="uk_sponsor_register_enabled",
)
async def refresh_uk_sponsor_register(ctx: dict[str, Any]) -> None:
    if not settings.uk_sponsor_register_enabled:
        return
    async with async_session_factory() as db:
        stored = await uk_sponsors_db.current_register_date(db)
    fetcher = SafeFetcher(POLICY)
    try:
        outcome = await uk_sponsor_register.refresh(
            fetcher=fetcher, policy=POLICY, stored_date=stored, store=_store
        )
    finally:
        await fetcher.aclose()
    intake_log.report(failed=int(outcome.status == "unavailable"), stored=outcome.rows)
    logger.info(
        "uk_sponsor_register.refreshed",
        extra={
            "extra_fields": {
                "status": outcome.status,
                "register_date": str(outcome.register_date),
                "rows": outcome.rows,
            }
        },
    )


def cron_job() -> CronJob:
    """Shared by the production and local workers."""
    return cron(
        refresh_uk_sponsor_register,
        hour={6},
        minute={23},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
