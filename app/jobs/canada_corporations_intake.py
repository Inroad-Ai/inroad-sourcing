"""Monthly cron: Canada Corporations intake. Does nothing unless
CANADA_CORPORATIONS_INTAKE_ENABLED, re-checked on every run."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from arq.cron import CronJob, cron

from app.core.settings import settings
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, JobBoardPolicy
from app.jobs.intake_runs import tracked
from app.jobs.register_common import log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import canada_corporations_intake

JOB_ID = "canada-corporations-intake"
JOB_TIMEOUT_SECONDS = 900
# The CSV is about 100 MB (2026-11-28); room to grow.
POLICY: JobBoardPolicy = replace(
    DEFAULT_JOB_BOARD_POLICY,
    max_response_bytes=250 * 1024 * 1024,
    max_decompressed_bytes=400 * 1024 * 1024,
    read_timeout_seconds=120.0,
    overall_timeout_seconds=600.0,
    max_total_requests=2,
)


@tracked(
    "canada_corporations",
    label="Canada corporations",
    group="Company registers",
    flag="canada_corporations_intake_enabled",
)
async def canada_corporations_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.canada_corporations_intake_enabled:
        return
    fetcher = SafeFetcher(POLICY)
    try:
        outcome = await canada_corporations_intake.run(
            fetcher=fetcher, policy=POLICY, store=store_entries
        )
    finally:
        await fetcher.aclose()
    log_outcome("canada_corporations_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        canada_corporations_intake_job,
        day={4},
        hour={5},
        minute={0},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
