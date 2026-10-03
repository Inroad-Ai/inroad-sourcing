"""arq worker entrypoint: `arq app.jobs.worker.WorkerSettings`. Runs as its
own process alongside the FastAPI app - not started by it, so it needs its
own logging setup; app.main's configure_logging() call never runs here."""

from __future__ import annotations

from typing import Any

from arq.connections import RedisSettings

from app.core.logging import configure_logging
from app.core.settings import settings
from app.jobs.research_company import research_company


async def _on_startup(ctx: dict[str, Any]) -> None:
    configure_logging()


class WorkerSettings:
    functions = [research_company]
    on_startup = _on_startup
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
