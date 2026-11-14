"""arq cron job for investor portfolios (app/services/portfolio_intake.py).
Daily; each investor is read once a week. Does nothing unless
PORTFOLIO_INTAKE_ENABLED, checked on every run. Fixed job id: one run at a
time. Every write is safe to repeat."""

from __future__ import annotations

import logging
from typing import Any

from arq import cron
from arq.cron import CronJob

from app.core.logging import exception_fields
from app.core.settings import settings
from app.services.portfolio_intake import PortfolioIntake

logger = logging.getLogger(__name__)

JOB_ID = "portfolio-intake"
JOB_TIMEOUT_SECONDS = 1800


async def intake_portfolios(ctx: dict[str, Any]) -> None:
    if not settings.portfolio_intake_enabled:
        logger.info("portfolio.intake_disabled")
        return
    try:
        await PortfolioIntake().run()
    except Exception as exc:  # noqa: BLE001 - logged without its message; the next run retries
        logger.error("portfolio.intake_failed", extra={"extra_fields": exception_fields(exc)})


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
