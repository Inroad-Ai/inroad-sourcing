"""Daily cron that probes register-lead domains for a Greenhouse, Lever or
Ashby board and records the job count. Does nothing unless
ATS_REFRESH_ENABLED, re-checked on every run. Its fixed job id keeps it to one
run at a time across workers."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from arq.cron import CronJob, cron

from app.core import intake_log
from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import ats_boards as ats_boards_db
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, JobBoardPolicy
from app.jobs.intake_runs import tracked
from app.services import ats_probe
from app.services.job_ingestion import JobIngestionService

logger = logging.getLogger(__name__)

JOB_ID = "ats-refresh"
JOB_TIMEOUT_SECONDS = 1800
STALE_AFTER = timedelta(days=7)
PAUSE_SECONDS = 1.0
# Each domain costs up to 6 listing requests (2 slugs x 3 providers).
POLICY: JobBoardPolicy = replace(
    DEFAULT_JOB_BOARD_POLICY,
    max_total_requests=12,
    max_boards=6,
    max_concurrent_boards=1,
    overall_timeout_seconds=60.0,
)


@tracked(
    "ats_boards",
    label="Job board search for new companies",
    group="Jobs",
    flag="ats_refresh_enabled",
)
async def refresh_ats_boards(
    ctx: dict[str, Any], *, service: JobIngestionService | None = None, pause: float = PAUSE_SECONDS
) -> None:
    if not settings.ats_refresh_enabled:
        return
    async with async_session_factory() as db:
        domains = await ats_boards_db.due_domains(
            db,
            checked_before=datetime.now(UTC) - STALE_AFTER,
            limit=settings.ats_refresh_domains_per_run,
        )
    found = 0
    for domain in domains:
        # A fresh service per domain: each gets its own request budget.
        result = await ats_probe.probe(domain, service or JobIngestionService(policy=POLICY))
        found += result.provider is not None
        async with async_session_factory() as db:
            await ats_boards_db.save_result(
                db,
                domain=domain,
                provider=result.provider.value if result.provider else None,
                slug=result.slug,
                job_count=result.job_count,
                checked_at=datetime.now(UTC),
            )
            await db.commit()
        await asyncio.sleep(pause)
    intake_log.report(read=len(domains), found=found)
    logger.info(
        "ats_refresh.done", extra={"extra_fields": {"domains": len(domains), "found": found}}
    )


def cron_job() -> CronJob:
    return cron(
        refresh_ats_boards,
        hour={6},
        minute={0},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
