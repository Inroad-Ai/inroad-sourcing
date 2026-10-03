"""FastAPI app wiring. Routes and middleware only - no route logic here."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import health
from app.core.database import engine
from app.core.logging import RequestLoggingMiddleware, configure_logging
from app.core.redis import shutdown_redis_pool, startup_redis_pool

configure_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await startup_redis_pool()
    yield
    await shutdown_redis_pool()
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title="Inroad Sourcing",
        description="Everything that fetches the outside world.",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(RequestLoggingMiddleware)

    app.include_router(health.router)

    return app


app = create_app()
