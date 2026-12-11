"""Daily cron: employers hiring on jobs.workinluxembourg.com (ADEM). The site is
a JavaScript app, so its public offers pages are rendered by Olostep. Does
nothing unless WORKINLUXEMBOURG_JOBS_ENABLED and OLOSTEP_API_KEY are set.
Every render is counted in the quota ledger first (10 a day), and the client
has its own per-run budget, so Olostep credits are never overspent."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from arq.cron import CronJob, cron

from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import api_quota as quota_db
from app.discovery.open_sources import job_boards
from app.domain.api_quota import QuotaRule
from app.domain.olostep import OlostepCallBudget, OlostepError
from app.jobs.register_common import store_entries
from app.net.olostep import OlostepClient

logger = logging.getLogger(__name__)

JOB_ID = "workinluxembourg-jobs"
QUOTA_SOURCE = "olostep_workinluxembourg"
QUOTAS = (QuotaRule(10, "day"),)


async def workinluxembourg_jobs_job(ctx: dict[str, Any]) -> None:
    if not settings.workinluxembourg_jobs_enabled:
        return
    key = settings.olostep_api_key.get_secret_value()
    if not key:
        logger.warning("workinluxembourg_jobs.no_olostep_key")
        return
    urls = job_boards.lu_offer_urls()
    client = OlostepClient(
        api_key=key, base_url=settings.olostep_base_url, budget=OlostepCallBudget(len(urls) * 2)
    )
    rendered = failed = 0
    found: dict[str, Any] = {}
    try:
        for url in urls:
            async with async_session_factory() as db:
                allowed = await quota_db.try_spend(
                    db, source=QUOTA_SOURCE, rules=QUOTAS, today=datetime.now(UTC).date()
                )
            if not allowed:
                break
            try:
                markdown = await client.scrape(url)
            except OlostepError as exc:
                failed += 1
                logger.warning(
                    "workinluxembourg_jobs.render_failed",
                    extra={"extra_fields": {"kind": type(exc).__name__}},
                )
                continue
            rendered += 1
            for entry in job_boards.lu_parse(markdown):
                found.setdefault(entry.external_id, entry)
    finally:
        await client.aclose()
    stored = await store_entries(list(found.values())) if found else 0
    logger.info(
        "workinluxembourg_jobs.done",
        extra={
            "extra_fields": {
                "rendered": rendered,
                "failed": failed,
                "found": len(found),
                "stored": stored,
            }
        },
    )


def cron_job() -> CronJob:
    return cron(
        workinluxembourg_jobs_job,
        hour={11},
        minute={40},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=900,
    )
