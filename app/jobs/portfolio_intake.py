"""arq cron job for investor portfolios (app/services/portfolio_intake.py).
Daily; each investor is read once a week. Does nothing unless
PORTFOLIO_INTAKE_ENABLED, checked on every run. Fixed job id: one run at a
time. Every write is safe to repeat."""

from __future__ import annotations

import logging
from typing import Any

from arq import cron
from arq.cron import CronJob

from app.core import intake_log
from app.core.logging import exception_fields
from app.core.settings import settings
from app.jobs.intake_runs import failure_code, tracked
from app.services.portfolio_intake import PortfolioIntake

logger = logging.getLogger(__name__)

JOB_ID = "portfolio-intake"
JOB_TIMEOUT_SECONDS = 1800
READ_OUTCOMES = ("complete", "baseline")


@tracked(
    "portfolios",
    label="Investor portfolios",
    group="Funding and investors",
    flag="portfolio_intake_enabled",
)
async def intake_portfolios(ctx: dict[str, Any]) -> None:
    if not settings.portfolio_intake_enabled:
        logger.info("portfolio.intake_disabled")
        return
    try:
        report = await PortfolioIntake().run()
    except Exception as exc:  # noqa: BLE001 - logged without its message; the next run retries
        logger.error("portfolio.intake_failed", extra={"extra_fields": exception_fields(exc)})
        intake_log.report(reason=failure_code(exc))
        return
    bad = [item.outcome for item in report.investors if item.outcome not in READ_OUTCOMES]
    intake_log.report(
        reason=f"investor_{max(set(bad), key=bad.count)}" if bad else None,
        read=len(report.investors) - len(bad),
        failed=len(bad),
        found=sum(item.entries for item in report.investors),
        stored=sum(item.added for item in report.investors),
    )


def cron_job() -> CronJob:
    return cron(
        intake_portfolios,
        hour={4},
        minute={23},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
