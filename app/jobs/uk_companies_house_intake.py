"""Monthly cron: UK Companies House intake. Does nothing unless
UK_COMPANIES_HOUSE_INTAKE_ENABLED and a key is set, re-checked on every
run. The key is never logged."""

from __future__ import annotations

import logging
from typing import Any

from arq.cron import CronJob, cron

from app.core import intake_log
from app.core.settings import settings
from app.discovery.uk_companies_house import basic_auth_header
from app.jobs.intake_runs import tracked
from app.jobs.register_common import API_POLICY, log_outcome, store_entries
from app.net.fetcher import SafeFetcher
from app.services import uk_companies_house_intake

logger = logging.getLogger(__name__)

JOB_ID = "uk-companies-house-intake"
JOB_TIMEOUT_SECONDS = 1200


@tracked(
    "uk_companies_house",
    label="UK Companies House",
    group="Company registers",
    flag="uk_companies_house_intake_enabled",
)
async def uk_companies_house_intake_job(ctx: dict[str, Any]) -> None:
    if not settings.uk_companies_house_intake_enabled:
        return
    key = settings.uk_companies_house_api_key.get_secret_value()
    if not key:
        logger.warning("uk_companies_house_intake.no_api_key")
        intake_log.report(reason=intake_log.MISSING_KEY)
        return
    fetcher = SafeFetcher(API_POLICY, extra_headers=basic_auth_header(key))
    try:
        outcome = await uk_companies_house_intake.run(
            fetcher=fetcher, policy=API_POLICY, store=store_entries
        )
    finally:
        await fetcher.aclose()
    log_outcome("uk_companies_house_intake.done", outcome)


def cron_job() -> CronJob:
    return cron(
        uk_companies_house_intake_job,
        day={5},
        hour={4},
        minute={0},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
