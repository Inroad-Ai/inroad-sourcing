"""Weekly cron: GitHub organisation intake. Does nothing unless
GITHUB_ORG_INTAKE_ENABLED and a token is set, re-checked on every run. The
token is never logged."""

from __future__ import annotations

import logging
from typing import Any

from arq.cron import CronJob, cron

from app.core import intake_log
from app.core.settings import settings
from app.discovery.github_orgs import auth_headers
from app.jobs.intake_runs import tracked
from app.jobs.register_common import API_POLICY, log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import github_org_intake

logger = logging.getLogger(__name__)

JOB_ID = "github-org-intake"
JOB_TIMEOUT_SECONDS = 300


@tracked(
    "github_org",
    label="GitHub organisations",
    group="Startup lists",
    flag="github_org_intake_enabled",
)
async def github_org_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.github_org_intake_enabled:
        return
    token = settings.github_token.get_secret_value()
    if not token:
        logger.warning("github_org_intake.no_token")
        intake_log.report(reason=intake_log.MISSING_KEY)
        return
    fetcher = SafeFetcher(API_POLICY, extra_headers=auth_headers(token))
    try:
        outcome = await github_org_intake.run(
            fetcher=fetcher, policy=API_POLICY, store=store_entries
        )
    finally:
        await fetcher.aclose()
    log_outcome("github_org_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        github_org_intake_job,
        weekday={0},  # Monday
        hour={3},
        minute={30},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
