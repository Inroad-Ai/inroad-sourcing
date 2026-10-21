"""arq worker entrypoint: `arq app.jobs.worker.WorkerSettings`. Runs as its
own process alongside the FastAPI app - not started by it, so it needs its
own logging setup; app.main's configure_logging() call never runs here."""

from __future__ import annotations

from typing import Any

from arq import cron
from arq.connections import RedisSettings

from app.core.logging import configure_logging
from app.core.settings import settings
from app.jobs.collect_company_signals import (
    SWEEP_INTERVAL_MINUTES,
    collect_company_signals,
    recover_signal_runs,
)
from app.jobs.research_company import research_company


async def _on_startup(ctx: dict[str, Any]) -> None:
    configure_logging()


class WorkerSettings:
    functions = [research_company, collect_company_signals]
    # Signal-run recovery: abandons runs whose workers kept dying and
    # re-enqueues stalled ones. Harmless while collection is disabled - a
    # re-enqueued run then just fails with `collection_disabled`.
    cron_jobs = [
        cron(
            recover_signal_runs,
            minute=set(range(0, 60, SWEEP_INTERVAL_MINUTES)),
            run_at_startup=False,
        )
    ]
    on_startup = _on_startup
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
