"""Expiring, owner-checked job leases, independent of arq's retained job ids."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol
from uuid import uuid4

from redis.exceptions import RedisError

logger = logging.getLogger(__name__)
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""
_RELEASE_GRACE_SECONDS = 30
# A slow answer from a hosted Redis must not cost a job its run.
_LOCK_IO_TIMEOUT = 5


class JobLockUnavailable(RuntimeError):
    """Ownership could not be checked; no work may start."""


class LockRedis(Protocol):
    async def set(self, key: str, value: str, *, nx: bool, px: int) -> object: ...

    async def eval(self, script: str, numkeys: int, key: str, token: str) -> object: ...


@asynccontextmanager
async def job_lock(redis: LockRedis, key: str, timeout_s: float) -> AsyncIterator[bool]:
    """The caller must enforce timeout_s so work ends before the lease expires."""
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("A positive finite job timeout is required")
    token = uuid4().hex
    try:
        async with asyncio.timeout(_LOCK_IO_TIMEOUT):
            acquired = bool(
                await redis.set(
                    key, token, nx=True, px=math.ceil((timeout_s + _RELEASE_GRACE_SECONDS) * 1000)
                )
            )
    except (RedisError, OSError, TimeoutError):
        raise JobLockUnavailable("Job ownership could not be checked") from None
    try:
        yield acquired
    finally:
        if acquired:
            try:

                async def release() -> None:
                    async with asyncio.timeout(_LOCK_IO_TIMEOUT):
                        await redis.eval(_RELEASE, 1, key, token)

                await asyncio.shield(release())
            except (RedisError, OSError, TimeoutError):
                # Expiry is the crash recovery path; a release outage must not retry a send.
                logger.warning("job lock release unavailable")
