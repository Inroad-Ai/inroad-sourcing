"""The parts of fallback that live in Redis, against a real one: the breaker,
the daily and per-minute caps, the pause after a 429, remembered keys and many
calls at once."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from pydantic import SecretStr
from redis.asyncio import Redis

from app.core.settings import settings
from app.domain.web_provider import WebCallBudget, key_id
from app.net import web_access
from tests.test_web_pool_fallback import Network, net

__all__ = ["net"]  # the shared fake network fixture

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def redis(monkeypatch):
    # The gate's key names are fixed per provider, so only those are cleared.
    client = Redis.from_url(settings.redis_url, decode_responses=True)

    async def clear() -> None:
        for pattern in (
            "web:*",
            "tinyfish:*",
            "keenable:*",
            "sourcing:tinyfish:*",
            "sourcing:keenable:*",
        ):
            keys = [key async for key in client.scan_iter(pattern)]
            if keys:
                await client.delete(*keys)

    await clear()
    monkeypatch.setattr(settings, "web_search_providers", ["tinyfish", "keenable"])
    for name in ("tinyfish_min_interval_ms", "keenable_min_interval_ms"):
        monkeypatch.setattr(settings, name, 0)
    monkeypatch.setattr(settings, "tinyfish_max_calls_per_minute", 0)
    yield client
    await clear()
    await client.aclose()


async def search(redis) -> str:
    """One search by a fresh pool, as a new request or worker would."""
    web = web_access.open_web(redis, WebCallBudget(20))
    assert web is not None
    try:
        hits = await web.search("acme")
        return hits[0].url.split("//")[1].split(".")[0]
    finally:
        await web.aclose()


def sent_to(net: Network, provider: str) -> int:
    return sum(1 for key in net.sent if key.startswith(provider))


async def test_the_breaker_skips_a_failing_provider_then_lets_it_back(net, redis):
    net.replies["tinyfish"] = httpx.Response(504)
    for _ in range(settings.olostep_breaker_threshold):
        assert await search(redis) == "keenable"
    failed = sent_to(net, "tinyfish")

    assert await search(redis) == "keenable"
    assert sent_to(net, "tinyfish") == failed  # breaker open: nothing sent

    # The cooldown ends, the provider is healthy again: one probe closes it.
    await redis.delete("tinyfish:breaker:open")
    del net.replies["tinyfish"]
    assert await search(redis) == "tinyfish"
    assert await redis.exists("tinyfish:breaker:fails") == 0


async def test_one_spent_key_does_not_open_the_breaker_for_the_others(net, redis, monkeypatch):
    monkeypatch.setattr(settings, "tinyfish_api_keys", SecretStr("a,b,c,d,e,tinyfish-9"))
    for key in "abcde":
        net.replies[key] = httpx.Response(402)

    assert await search(redis) == "tinyfish"
    assert net.sent == ["a", "b", "c", "d", "e", "tinyfish-9"]
    assert await redis.exists("tinyfish:breaker:open") == 0


async def test_the_daily_cap_moves_calls_to_the_next_provider(net, redis, monkeypatch):
    monkeypatch.setattr(settings, "tinyfish_max_calls_per_day", 2)

    answers = [await search(redis) for _ in range(4)]

    assert answers == ["tinyfish", "tinyfish", "keenable", "keenable"]
    assert sent_to(net, "tinyfish") == 2


async def test_the_minute_limit_moves_calls_to_the_next_provider(net, redis, monkeypatch):
    monkeypatch.setattr(settings, "tinyfish_max_calls_per_minute", 2)
    monkeypatch.setattr(settings, "tinyfish_pace_max_wait_seconds", 1.0)

    answers = [await search(redis) for _ in range(3)]

    assert answers == ["tinyfish", "tinyfish", "keenable"]
    assert sent_to(net, "tinyfish") == 2


async def test_after_a_429_other_runs_hold_off_that_provider(net, redis, monkeypatch):
    # The pause outlasts the wait a call accepts, so it is refused, not queued.
    monkeypatch.setattr(settings, "tinyfish_min_interval_ms", 1)
    monkeypatch.setattr(settings, "tinyfish_pace_max_wait_seconds", 1.0)
    net.replies["tinyfish"] = httpx.Response(429, headers={"Retry-After": "30"})
    assert await search(redis) == "keenable"
    before = sent_to(net, "tinyfish")

    del net.replies["tinyfish"]
    assert await search(redis) == "keenable"
    assert sent_to(net, "tinyfish") == before


async def test_set_aside_keys_come_back_when_their_time_is_up(net, redis):
    net.replies["tinyfish-1"] = httpx.Response(402)
    net.replies["tinyfish-2"] = httpx.Response(401)
    assert await search(redis) == "keenable"
    spent = f"web:key:tinyfish:{key_id('tinyfish-1')}:empty"
    refused = f"web:key:tinyfish:{key_id('tinyfish-2')}:refused"

    assert 0 < await redis.ttl(spent) <= 24 * 3600
    assert 23 * 3600 < await redis.ttl(refused) <= 24 * 3600

    net.sent.clear()
    assert await search(redis) == "keenable"
    assert net.sent == ["keenable-1"]  # both keys skipped without a request

    await redis.delete(spent)  # what expiry does at the next UTC day
    net.replies.clear()
    net.sent.clear()
    assert await search(redis) == "tinyfish"
    assert net.sent == ["tinyfish-1"]


async def test_many_calls_at_once_all_get_an_answer(net, redis):
    net.replies["tinyfish-1"] = httpx.Response(402)

    answers = await asyncio.gather(*(search(redis) for _ in range(50)))

    assert answers == ["tinyfish"] * 50
    assert net.sent.count("tinyfish-2") == 50
    assert net.sent.count("tinyfish-1") <= 50
    assert await redis.exists(f"web:key:tinyfish:{key_id('tinyfish-1')}:empty") == 1


async def test_with_redis_unreachable_fallback_still_works(net, redis):
    dead = Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.2)
    net.replies["tinyfish-1"] = httpx.Response(402)
    net.replies["tinyfish-2"] = httpx.Response(504)

    assert await search(dead) == "keenable"
    assert net.sent == ["tinyfish-1", "tinyfish-2", "keenable-1"]
    await dead.aclose()
