"""The Redis rate gate (app/core/rate_gate.py) against a real Redis
(REDIS_URL; docker-compose locally, a service container in CI). Each test
uses its own key prefix and removes it afterwards.

Pacing assertions compare the waits Redis hands out - computed from Redis'
own clock - so they do not depend on this process's scheduling."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from redis.asyncio import Redis

from app.core.rate_gate import (
    RateGateDeadline,
    RateGateDenied,
    RateGateUnavailable,
    RedisRateGate,
)
from app.core.settings import settings
from app.domain.signal_policy import RateGatePolicy, decide_rate_gate
from app.domain.signals import SignalFailureCode, SignalProvider

INTERVAL_MS = 200
POLICY = RateGatePolicy(
    min_interval=timedelta(milliseconds=INTERVAL_MS),
    max_wait=timedelta(milliseconds=1_000),
    cooldown_after_rate_limited=timedelta(milliseconds=400),
)
SLACK_MS = 60  # Redis TIME advances between calls; waits shrink by that much


@pytest.fixture
async def redis():
    client = Redis.from_url(settings.redis_url)
    yield client
    await client.aclose()


@pytest.fixture
async def prefix(redis):
    value = f"test:rate:{uuid.uuid4().hex[:10]}"
    yield value
    keys = [key async for key in redis.scan_iter(f"{value}:*")]
    if keys:
        await redis.delete(*keys)


def gate(redis, prefix, policy=POLICY, **kwargs) -> RedisRateGate:
    return RedisRateGate(redis, SignalProvider.GDELT, policy, key_prefix=prefix, **kwargs)


async def server_ms(redis) -> int:
    seconds, micros = await redis.time()
    return seconds * 1000 + micros // 1000


# --- pacing ------------------------------------------------------------------------------


async def test_the_first_caller_goes_now_and_the_next_waits_one_interval(redis, prefix):
    g = gate(redis, prefix)
    assert (await g.reserve()).wait_ms == 0
    second = await g.reserve()
    assert INTERVAL_MS - SLACK_MS <= second.wait_ms <= INTERVAL_MS


async def test_a_wait_beyond_max_wait_is_denied_without_reserving(redis, prefix):
    g = gate(redis, prefix)
    waits = []
    with pytest.raises(RateGateDenied) as denied:
        for _ in range(20):
            waits.append((await g.reserve()).wait_ms)
    assert denied.value.code is SignalFailureCode.RATE_LIMITED
    assert len(waits) == 1_000 // INTERVAL_MS + 1  # 0, 200, ..., 1000
    next_free = int(await redis.get(g.next_free_key))
    with pytest.raises(RateGateDenied):
        await g.reserve()
    assert int(await redis.get(g.next_free_key)) == next_free  # denial changed nothing


async def test_concurrent_workers_on_separate_connections_are_spaced(prefix):
    """Twelve workers, each with its own Redis connection, reserve at once:
    the granted slots are exactly one interval apart, and the overflow is
    denied - nothing is granted twice and nothing bypasses the queue."""
    clients = [Redis.from_url(settings.redis_url) for _ in range(12)]
    try:
        results = await asyncio.gather(
            *(gate(client, prefix).reserve() for client in clients), return_exceptions=True
        )
    finally:
        for client in clients:
            await client.aclose()
    granted = sorted(r.wait_ms for r in results if not isinstance(r, Exception))
    denied = [r for r in results if isinstance(r, RateGateDenied)]
    assert len(granted) == 1_000 // INTERVAL_MS + 1
    assert len(denied) == 12 - len(granted)
    assert all(not isinstance(r, Exception) or isinstance(r, RateGateDenied) for r in results)
    # Absolute slots (wait + the moment each was granted) are one interval
    # apart; in waits that shows as gaps of interval minus elapsed time.
    gaps = [later - earlier for earlier, later in zip(granted, granted[1:], strict=False)]
    assert all(INTERVAL_MS - SLACK_MS <= gap <= INTERVAL_MS for gap in gaps), gaps


async def test_keys_expire_on_their_own(redis, prefix):
    g = gate(redis, prefix)
    await g.reserve()
    assert 0 < await redis.pttl(g.next_free_key) <= INTERVAL_MS + 60_000


# --- cooldown ----------------------------------------------------------------------------------


async def test_a_cooldown_stops_every_caller_until_it_ends(redis, prefix):
    first, second = gate(redis, prefix), gate(redis, prefix)
    await first.cooldown()
    with pytest.raises(RateGateDenied) as denied:
        await second.reserve()
    assert 0 < denied.value.retry_after_ms <= 400
    await asyncio.sleep(0.45)
    assert (await second.reserve()).wait_ms == 0


async def test_a_cooldown_only_ever_extends(redis, prefix):
    long = gate(
        redis,
        prefix,
        RateGatePolicy(
            min_interval=timedelta(milliseconds=INTERVAL_MS),
            max_wait=timedelta(seconds=1),
            cooldown_after_rate_limited=timedelta(seconds=30),
        ),
    )
    await long.cooldown()
    until = int(await redis.get(long.cooldown_key))
    await gate(redis, prefix).cooldown()  # a shorter cooldown arrives later
    assert int(await redis.get(long.cooldown_key)) == until


# --- fail closed ----------------------------------------------------------------------------------


async def test_corrupt_gate_state_fails_closed(redis, prefix):
    g = gate(redis, prefix)
    await redis.set(g.next_free_key, "not-a-number")
    with pytest.raises(RateGateUnavailable):
        await g.reserve()
    await redis.delete(g.next_free_key)
    await redis.set(g.cooldown_key, "garbage")
    with pytest.raises(RateGateUnavailable):
        await g.reserve()


async def test_an_unreachable_redis_fails_closed(prefix):
    client = Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.2)
    try:
        with pytest.raises(RateGateUnavailable) as unavailable:
            await gate(client, prefix).acquire(remaining_seconds=5)
        assert unavailable.value.code is SignalFailureCode.RATE_GATE_UNAVAILABLE
    finally:
        await client.aclose()


class _Stub:
    def __init__(self, reply=None, delay: float = 0.0, error: Exception | None = None) -> None:
        self.reply, self.delay, self.error = reply, delay, error

    async def eval(self, *args):
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.reply


@pytest.mark.parametrize(
    "stub",
    [
        _Stub(delay=5.0),  # Redis too slow
        _Stub(reply=["x", 0, 0]),  # nonsense
        _Stub(reply=[1, 0]),  # wrong shape
        _Stub(reply=None),
        _Stub(reply=[7, 0, 0]),  # unknown verdict
        _Stub(error=RuntimeError("NOSCRIPT")),
    ],
)
async def test_untrustworthy_replies_fail_closed(stub):
    g = RedisRateGate(stub, SignalProvider.GDELT, POLICY, timeout_seconds=0.1)
    with pytest.raises(RateGateUnavailable):
        await g.acquire(remaining_seconds=5)


# --- cancellation and deadlines ------------------------------------------------------------------


async def test_a_cancelled_waiter_does_not_give_its_slot_back(redis, prefix):
    g = gate(redis, prefix)
    await g.reserve()  # slot now; the next waits one interval
    waiter = asyncio.create_task(g.acquire(remaining_seconds=5))
    await asyncio.sleep(0.05)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    after = await g.reserve()
    assert after.wait_ms >= 2 * INTERVAL_MS - SLACK_MS - 50  # behind the cancelled slot


async def test_a_slot_after_the_deadline_is_refused_and_spent(redis, prefix):
    g = gate(redis, prefix)
    await g.reserve()
    with pytest.raises(RateGateDeadline):
        await g.acquire(remaining_seconds=0.05)
    assert (await g.reserve()).wait_ms >= 2 * INTERVAL_MS - SLACK_MS - 50


async def test_acquire_actually_waits_for_the_slot(redis, prefix):
    g = gate(redis, prefix)
    await g.acquire(remaining_seconds=5)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await g.acquire(remaining_seconds=5)
    assert loop.time() - started >= (INTERVAL_MS - SLACK_MS) / 1000


# --- the script matches the specification ---------------------------------------------------------


@pytest.mark.parametrize(
    ("next_free_offset", "cooldown_offset"),
    [
        (None, None),  # fresh
        (-5_000, None),  # a slot in the past banks no credit
        (300, None),  # wait inside max_wait
        (1_000, None),  # exactly max_wait
        (1_500, None),  # beyond max_wait
        (None, 2_000),  # cooling down
        (None, -1_000),  # cooldown over
    ],
)
async def test_the_lua_script_matches_decide_rate_gate(
    redis, prefix, next_free_offset, cooldown_offset
):
    g = gate(redis, prefix)
    now = await server_ms(redis)
    next_free = None if next_free_offset is None else now + next_free_offset
    cooldown = None if cooldown_offset is None else now + cooldown_offset
    if next_free is not None:
        await redis.set(g.next_free_key, next_free, px=60_000)
    if cooldown is not None:
        await redis.set(g.cooldown_key, cooldown, px=60_000)

    expected = decide_rate_gate(
        now_ms=now, next_free_ms=next_free, cooldown_until_ms=cooldown, policy=POLICY
    )
    try:
        reservation = await g.reserve()
    except RateGateDenied:
        assert expected.allowed is False
        return
    assert expected.allowed is True
    assert expected.wait_ms - SLACK_MS <= reservation.wait_ms <= expected.wait_ms
