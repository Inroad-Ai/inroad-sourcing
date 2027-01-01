"""Monthly cron: NL IND sponsor intake. Does nothing unless
NL_IND_REGISTER_ENABLED, re-checked on every run."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from arq.cron import CronJob, cron

from app.core.settings import settings
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, JobBoardPolicy
from app.jobs.intake_runs import tracked
from app.jobs.register_common import log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import nl_ind_intake

JOB_ID = "nl-ind-intake"
JOB_TIMEOUT_SECONDS = 300
# The page is about 1 MB (2026-11-28); room to grow.
POLICY: JobBoardPolicy = replace(
    DEFAULT_JOB_BOARD_POLICY,
    max_response_bytes=8 * 1024 * 1024,
    max_decompressed_bytes=32 * 1024 * 1024,
    read_timeout_seconds=60.0,
    overall_timeout_seconds=120.0,
    max_total_requests=2,
)


@tracked(
    "nl_ind",
    label="Netherlands IND sponsors",
    group="Company registers",
    flag="nl_ind_register_enabled",
)
async def nl_ind_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.nl_ind_register_enabled:
        return
    fetcher = SafeFetcher(POLICY)
    try:
        outcome = await nl_ind_intake.run(fetcher=fetcher, policy=POLICY, store=store_entries)
    finally:
        await fetcher.aclose()
    log_outcome("nl_ind_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        nl_ind_intake_job,
        day={6},
        hour={5},
        minute={30},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
