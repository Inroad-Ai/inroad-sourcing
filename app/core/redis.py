"""One shared arq Redis pool, lazy singleton. Routes/jobs enqueue work or
touch Redis through this, never construct their own connection."""

from __future__ import annotations

from arq import ArqRedis, create_pool
from arq.connections import RedisSettings

from app.core.settings import settings

_pool: ArqRedis | None = None


async def startup_redis_pool() -> None:
    global _pool
    _pool = await create_pool(
        RedisSettings.from_dsn(settings.redis_url), default_queue_name=settings.arq_queue_name
    )


async def shutdown_redis_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.aclose()
    _pool = None


def get_redis_pool() -> ArqRedis:
    if _pool is None:
        raise RuntimeError("redis pool not started - startup_redis_pool() must run first")
    return _pool


async def ping_redis() -> bool:
    return bool(await get_redis_pool().ping())
