"""Liveness and readiness checks."""

from __future__ import annotations

import logging

from arq.constants import health_check_key_suffix
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.core.database import ping_database
from app.core.redis import get_redis_pool, ping_redis
from app.core.settings import settings
from app.schemas.health import DependencyStatus, HealthResponse, ReadyResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["meta"])


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """Process liveness. Never checks dependencies - a dependency outage
    should not make the orchestrator restart a process that's otherwise fine."""
    return HealthResponse(status="ok")


@router.get("/ready")
async def ready() -> JSONResponse:
    """Dependency readiness. 200 only when Postgres and Redis both answer."""
    postgres_ok = await _check(ping_database)
    redis_ok = await _check(ping_redis)
    worker_ok = await _check(_worker_heartbeat)

    body = ReadyResponse(
        status="ok" if postgres_ok and redis_ok and worker_ok else "unavailable",
        dependencies=DependencyStatus(postgres=postgres_ok, redis=redis_ok, worker=worker_ok),
    )
    status_code = 200 if postgres_ok and redis_ok and worker_ok else 503
    return JSONResponse(status_code=status_code, content=body.model_dump())


async def _check(probe) -> bool:
    try:
        return bool(await probe())
    except Exception:
        logger.exception("readiness check failed")
        return False


async def _worker_heartbeat() -> bool:
    return await get_redis_pool().exists(f"{settings.arq_queue_name}{health_check_key_suffix}") > 0
