"""Per-caller quotas (app/core/caller_quota) on real Redis: counting per
authenticated service and bucket, window expiry, a key without a TTL, and
fail-closed behavior when Redis cannot answer."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from redis.asyncio import Redis

from app.core.caller_quota import (
    CallerQuota,
    QuotaExceededError,
    QuotaLimit,
    QuotaUnavailableError,
)
from app.core.settings import settings


@pytest.fixture
async def redis():
    client = Redis.from_url(settings.redis_url)
    prefix = f"test:quota:{uuid.uuid4().hex}"
    try:
        yield client, prefix
    finally:
        keys = [key async for key in client.scan_iter(f"{prefix}:*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


LIMIT = QuotaLimit("read", 3, timedelta(minutes=1))


async def test_counts_per_service_and_refuses_past_the_limit(redis):
    client, prefix = redis
    quota = CallerQuota(client, key_prefix=prefix)
    assert [await quota.consume(LIMIT, "svc-a") for _ in range(3)] == [2, 1, 0]
    with pytest.raises(QuotaExceededError) as caught:
        await quota.consume(LIMIT, "svc-a")
    assert 1 <= caught.value.retry_after_seconds <= 60
    # Another service, and another bucket, have their own windows.
    assert await quota.consume(LIMIT, "svc-b") == 2
    assert await quota.consume(QuotaLimit("run_create", 1, timedelta(hours=1)), "svc-a") == 0


async def test_the_window_expires(redis):
    client, prefix = redis
    quota = CallerQuota(client, key_prefix=prefix)
    short = QuotaLimit("read", 1, timedelta(milliseconds=200))
    await quota.consume(short, "svc")
    with pytest.raises(QuotaExceededError):
        await quota.consume(short, "svc")
    await asyncio.sleep(0.3)
    assert await quota.consume(short, "svc") == 0


async def test_a_counter_without_ttl_gets_one(redis):
    client, prefix = redis
    quota = CallerQuota(client, key_prefix=prefix)
    key = quota.key(LIMIT, "svc")
    await client.set(key, 100)  # left by something else, no expiry
    with pytest.raises(QuotaExceededError):
        await quota.consume(LIMIT, "svc")
    assert 0 < await client.pttl(key) <= 60_000


async def test_concurrent_requests_never_exceed_the_limit(redis):
    client, prefix = redis
    quota = CallerQuota(client, key_prefix=prefix)
    limit = QuotaLimit("read", 5, timedelta(minutes=1))
    results = await asyncio.gather(
        *(quota.consume(limit, "svc") for _ in range(20)), return_exceptions=True
    )
    assert sum(not isinstance(r, Exception) for r in results) == 5
    assert all(isinstance(r, QuotaExceededError) for r in results if isinstance(r, Exception))


class Broken:
    def __init__(self, behavior):
        self.behavior = behavior

    async def eval(self, *args):
        return await self.behavior()


async def _raise():
    raise ConnectionError("redis down")


async def _hang():
    await asyncio.sleep(10)


async def _odd():
    return ["x"]


async def _negative():
    return [0, -1]


@pytest.mark.parametrize("behavior", [_raise, _hang, _odd, _negative])
async def test_no_trustworthy_answer_refuses(behavior, caplog):
    quota = CallerQuota(Broken(behavior), timeout_seconds=0.05)
    with pytest.raises(QuotaUnavailableError):
        await quota.consume(LIMIT, "svc")
    assert "redis down" not in caplog.text


async def test_unreachable_real_redis_refuses():
    client = Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.2)
    try:
        with pytest.raises(QuotaUnavailableError):
            await CallerQuota(client).consume(LIMIT, "svc")
    finally:
        await client.aclose()


def test_a_quota_needs_a_positive_limit_and_window():
    with pytest.raises(ValueError):
        QuotaLimit("read", 0, timedelta(minutes=1))
    with pytest.raises(ValueError):
        QuotaLimit("read", 1, timedelta(0))
