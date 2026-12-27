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
    RedisInFlightLimit,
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


async def test_cancelled_waiters_give_their_minute_budget_places_back(redis, prefix):
    """10 calls go out, 10 more are cancelled while they wait their turn: the
    cancelled ones never went out, so the next call still gets a place."""
    budget = RateGatePolicy(
        min_interval=timedelta(milliseconds=50),
        max_wait=timedelta(seconds=70),
        cooldown_after_rate_limited=timedelta(milliseconds=400),
        max_per_minute=20,
    )
    g = gate(redis, prefix, budget)
    for _ in range(10):
        await g.reserve()
    waiters = [asyncio.create_task(g.acquire(remaining_seconds=30)) for _ in range(10)]
    await asyncio.sleep(0.1)
    for waiter in waiters:
        waiter.cancel()
    results = await asyncio.gather(*waiters, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)
    assert await redis.llen(g.recent_key) <= 11  # the one whose turn came may stay
    # Only the spacing the cancelled callers booked is left, not a minute.
    assert (await g.reserve(within_seconds=2)).wait_ms <= 2_000


async def test_a_slot_after_the_deadline_is_refused_without_booking_it(redis, prefix):
    g = gate(redis, prefix)
    await g.reserve()
    next_free = await redis.get(g.next_free_key)
    with pytest.raises(RateGateDeadline):
        await g.acquire(remaining_seconds=0.05)
    assert await redis.get(g.next_free_key) == next_free  # nothing booked
    assert (await g.reserve()).wait_ms <= INTERVAL_MS  # the next caller is not pushed back


async def test_a_refusal_past_the_deadline_leaves_the_minute_budget_alone(redis, prefix):
    g = gate(redis, prefix, BURST)
    for _ in range(5):
        await g.reserve()
    recent = await redis.lrange(g.recent_key, 0, -1)
    with pytest.raises(RateGateDeadline):  # the sixth waits about a minute, 1 s is left
        await g.acquire(remaining_seconds=1)
    assert await redis.lrange(g.recent_key, 0, -1) == recent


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


# --- a per-minute budget ---------------------------------------------------------------------

BURST = RateGatePolicy(
    min_interval=timedelta(milliseconds=10),
    max_wait=timedelta(seconds=70),
    cooldown_after_rate_limited=timedelta(milliseconds=400),
    max_per_minute=5,
)
TIGHT_BURST = RateGatePolicy(
    min_interval=timedelta(milliseconds=10),
    max_wait=timedelta(seconds=1),
    cooldown_after_rate_limited=timedelta(milliseconds=400),
    max_per_minute=5,
)


async def test_a_per_minute_budget_lets_a_burst_out_then_holds_the_next_call(redis, prefix):
    g = gate(redis, prefix, BURST)
    waits = [(await g.reserve()).wait_ms for _ in range(5)]
    assert max(waits) <= 4 * 10  # the whole budget goes out together
    sixth = await g.reserve()
    # The sixth waits until the first slot is a minute old.
    assert 60_000 - 4 * 10 - SLACK_MS <= sixth.wait_ms <= 60_000


async def test_a_call_past_the_budget_and_max_wait_is_denied_without_reserving(redis, prefix):
    g = gate(redis, prefix, TIGHT_BURST)
    for _ in range(5):
        await g.reserve()
    recent = await redis.lrange(g.recent_key, 0, -1)
    with pytest.raises(RateGateDenied):
        await g.reserve()
    assert await redis.lrange(g.recent_key, 0, -1) == recent  # denial changed nothing


async def test_workers_on_separate_connections_share_one_minute_budget(prefix):
    clients = [Redis.from_url(settings.redis_url) for _ in range(12)]
    try:
        results = await asyncio.gather(
            *(gate(client, prefix, TIGHT_BURST).reserve() for client in clients),
            return_exceptions=True,
        )
    finally:
        for client in clients:
            await client.aclose()
    assert sum(not isinstance(r, Exception) for r in results) == 5
    assert all(not isinstance(r, Exception) or isinstance(r, RateGateDenied) for r in results)


async def test_with_no_minute_budget_nothing_is_counted(redis, prefix):
    g = gate(redis, prefix)
    await g.reserve()
    assert await redis.exists(g.recent_key) == 0


async def test_the_minute_budget_expires_on_its_own(redis, prefix):
    g = gate(redis, prefix, BURST)
    await g.reserve()
    assert 0 < await redis.pttl(g.recent_key) <= 10 + 60_000 + 60_000


async def test_corrupt_minute_budget_state_fails_closed(redis, prefix):
    g = gate(redis, prefix, BURST)
    await redis.rpush(g.recent_key, *(["garbage"] * 5))
    with pytest.raises(RateGateUnavailable):
        await g.reserve()


async def test_a_cooldown_can_be_as_long_as_the_provider_asks(redis, prefix):
    g = gate(redis, prefix)
    await g.cooldown(timedelta(seconds=7))
    with pytest.raises(RateGateDenied) as denied:
        await g.reserve()
    assert 7_000 - SLACK_MS <= denied.value.retry_after_ms <= 7_000


@pytest.mark.parametrize(
    "recent_offsets",
    [
        [],  # nothing sent this minute
        [-50_000, -40_000, -30_000, -20_000],  # one place left
        [-50_000, -40_000, -30_000, -20_000, -10_000],  # full: wait for the oldest
        [-59_900, -40_000, -30_000, -20_000, -10_000],  # full: the oldest frees almost now
        [-70_000, -50_000, -40_000, -30_000, -20_000, -10_000],  # an old slot no longer counts
    ],
)
async def test_the_lua_script_matches_decide_rate_gate_with_a_minute_budget(
    redis, prefix, recent_offsets
):
    g = gate(redis, prefix, BURST)
    now = await server_ms(redis)
    recent = [now + offset for offset in recent_offsets]
    if recent:
        await redis.rpush(g.recent_key, *recent)
    expected = decide_rate_gate(
        now_ms=now,
        next_free_ms=None,
        cooldown_until_ms=None,
        policy=BURST,
        recent_slots_ms=recent,
    )
    reservation = await g.reserve()
    assert expected.allowed is True
    assert expected.wait_ms - SLACK_MS <= reservation.wait_ms <= expected.wait_ms


# --- calls open at once ----------------------------------------------------------------------


def in_flight(redis, prefix, **kwargs) -> RedisInFlightLimit:
    kwargs.setdefault("max_in_flight", 3)
    kwargs.setdefault("lease", timedelta(seconds=30))
    return RedisInFlightLimit(redis, "olostep", key_prefix=prefix, poll_seconds=0.02, **kwargs)


async def test_only_so_many_calls_are_open_at_once_and_a_release_lets_the_next_in(redis, prefix):
    limit = in_flight(redis, prefix)
    leases = [await limit.acquire(remaining_seconds=1) for _ in range(3)]
    waiter = asyncio.create_task(limit.acquire(remaining_seconds=5))
    await asyncio.sleep(0.1)
    assert not waiter.done()  # the fourth waits for a place
    await limit.release(leases[0])
    assert await asyncio.wait_for(waiter, timeout=1)
    assert await redis.zcard(limit.key) == 3


async def test_no_place_in_time_is_denied(redis, prefix):
    limit = in_flight(redis, prefix)
    for _ in range(3):
        await limit.acquire(remaining_seconds=1)
    with pytest.raises(RateGateDenied):
        await limit.acquire(remaining_seconds=0.1)
    assert await redis.zcard(limit.key) == 3


async def test_a_dead_workers_place_frees_on_its_own(redis, prefix):
    limit = in_flight(redis, prefix, max_in_flight=1, lease=timedelta(milliseconds=200))
    await limit.acquire(remaining_seconds=1)  # never released
    assert await limit.acquire(remaining_seconds=1)  # waits out the lease
    assert 0 < await redis.pttl(limit.key) <= 200


class RunsThenHangs:
    """Redis runs the script, then the reply never arrives: the place is taken
    in Redis but the caller never learns its lease id."""

    def __init__(self, redis) -> None:
        self._redis = redis
        self.ran = asyncio.Event()

    async def eval(self, *args):
        await self._redis.eval(*args)
        self.ran.set()
        await asyncio.sleep(10)

    async def zrem(self, *args):
        return await self._redis.zrem(*args)


async def test_a_reply_lost_after_the_place_was_taken_gives_the_place_back(redis, prefix):
    limit = RedisInFlightLimit(
        RunsThenHangs(redis),
        "olostep",
        max_in_flight=3,
        lease=timedelta(seconds=30),
        timeout_seconds=0.1,
        key_prefix=prefix,
    )
    with pytest.raises(RateGateUnavailable):
        await limit.acquire(remaining_seconds=1)
    assert await redis.zcard(limit.key) == 0


async def test_a_caller_cancelled_after_the_place_was_taken_gives_it_back(redis, prefix):
    hanging = RunsThenHangs(redis)
    limit = RedisInFlightLimit(
        hanging, "olostep", max_in_flight=3, lease=timedelta(seconds=30), key_prefix=prefix
    )
    waiter = asyncio.create_task(limit.acquire(remaining_seconds=1))
    await asyncio.wait_for(hanging.ran.wait(), timeout=1)
    assert await redis.zcard(limit.key) == 1  # taken in Redis, not yet known to the caller
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert await redis.zcard(limit.key) == 0


async def test_workers_on_separate_connections_share_the_places(prefix):
    clients = [Redis.from_url(settings.redis_url) for _ in range(8)]
    try:
        results = await asyncio.gather(
            *(in_flight(c, prefix).acquire(remaining_seconds=0.1) for c in clients),
            return_exceptions=True,
        )
    finally:
        for client in clients:
            await client.aclose()
    assert sum(isinstance(r, str) for r in results) == 3
    assert all(isinstance(r, str | RateGateDenied) for r in results)


# --- the web providers' defaults -----------------------------------------------------------------


@pytest.fixture
async def web_keys(redis):
    async def clear() -> None:
        for provider in ("olostep", "firecrawl"):
            keys = [key async for key in redis.scan_iter(f"sourcing:{provider}:rate:*")]
            if keys:
                await redis.delete(*keys)

    await clear()
    yield
    await clear()


def _defaults(monkeypatch, *names: str) -> None:
    from app.core.settings import Settings

    for name in names:
        monkeypatch.setattr(settings, name, Settings.model_fields[name].default)


OLOSTEP_PACING = (
    "olostep_min_interval_ms",
    "olostep_max_calls_per_minute",
    "olostep_max_in_flight",
    "olostep_pace_max_wait_seconds",
    "olostep_rate_limited_cooldown_seconds",
    "olostep_max_calls_per_day",
)


async def test_twenty_olostep_searches_go_out_together_not_one_every_two_seconds(
    redis, web_keys, monkeypatch
):
    """One customer search fires about 20 searches at once. One every 2 s made
    them take 40 s; now they all get their turn within seconds, and a call
    past the minute budget would wait about a minute, past the 40 s it may
    wait, so it is refused like any call that waits too long."""
    from app.core.olostep_gate import OlostepGateClosed, provider_gate

    _defaults(monkeypatch, *OLOSTEP_PACING)
    budget = settings.olostep_max_calls_per_minute
    assert budget == 30  # the 30 a minute one call every 2 s gave before
    paces = [provider_gate(redis, "olostep")._pace for _ in range(budget)]  # type: ignore[union-attr]
    reservations = await asyncio.gather(*(pace.reserve() for pace in paces))  # type: ignore[union-attr]
    # 29 gaps of 300 ms: under 9 s, against 58 s at one call every 2 s.
    assert max(r.wait_ms for r in reservations) <= (budget - 1) * 300

    with pytest.raises(OlostepGateClosed, match="rate_limited"):
        await provider_gate(redis, "olostep").before_call()  # type: ignore[union-attr]
    in_flight_key = "sourcing:olostep:rate:olostep:in_flight"
    assert await redis.zcard(in_flight_key) == 0  # the refused call gave its place back


async def test_a_turn_past_the_time_left_after_waiting_for_a_place_books_nothing(
    redis, web_keys, monkeypatch
):
    """Waiting for a place used most of the max wait; a turn that would start
    after what is left is refused, and must not hold a minute-budget slot."""
    from app.core.olostep_gate import OlostepGateClosed, provider_gate

    _defaults(monkeypatch, *OLOSTEP_PACING)
    gate_ = provider_gate(redis, "olostep")
    assert gate_ is not None
    pace = gate_._pace
    await pace.reserve()  # type: ignore[union-attr]
    # The next turn is 300 ms out; only 100 ms of the wait is left.
    monkeypatch.setattr(gate_, "_pace_wait", 0.1)
    recent = await redis.lrange(pace.recent_key, 0, -1)  # type: ignore[union-attr]
    next_free = await redis.get(pace.next_free_key)  # type: ignore[union-attr]
    with pytest.raises(OlostepGateClosed, match="rate_limited"):
        await gate_.before_call()
    assert await redis.lrange(pace.recent_key, 0, -1) == recent  # type: ignore[union-attr]
    assert await redis.get(pace.next_free_key) == next_free  # type: ignore[union-attr]


async def test_olostep_keeps_at_most_six_calls_open(redis, web_keys, monkeypatch):
    from app.core.olostep_gate import provider_gate

    _defaults(monkeypatch, *OLOSTEP_PACING)
    monkeypatch.setattr(settings, "olostep_min_interval_ms", 1)
    gate_ = provider_gate(redis, "olostep")
    assert gate_ is not None
    leases = [await gate_.before_call() for _ in range(6)]
    seventh = asyncio.create_task(gate_.before_call())
    await asyncio.sleep(0.4)
    assert not seventh.done()
    await gate_.release(leases[0])
    assert await asyncio.wait_for(seventh, timeout=2)


async def test_a_rate_limited_olostep_pauses_ten_seconds(redis, web_keys, monkeypatch):
    from app.core.olostep_gate import provider_gate

    _defaults(monkeypatch, *OLOSTEP_PACING)
    gate_ = provider_gate(redis, "olostep")
    assert gate_ is not None
    await gate_.rate_limited()
    with pytest.raises(RateGateDenied) as denied:
        await gate_._pace.reserve()  # type: ignore[union-attr]
    assert 10_000 - SLACK_MS <= denied.value.retry_after_ms <= 10_000


async def test_one_olostep_429_waits_out_the_cooldown_instead_of_failing_the_next_calls(
    redis, web_keys, monkeypatch
):
    """One 429 with no Retry-After starts the cooldown. Its retry and the 8
    calls after it wait the cooldown out and then go out; none is refused."""
    import httpx

    from app.core.olostep_gate import provider_gate
    from app.domain.olostep import OlostepCallBudget
    from tests.test_olostep import Api, scrape_reply

    _defaults(monkeypatch, *OLOSTEP_PACING)
    monkeypatch.setattr(settings, "olostep_rate_limited_cooldown_seconds", 1)
    gate_ = provider_gate(redis, "olostep")
    assert gate_ is not None
    api = Api(httpx.Response(429), *(scrape_reply("# Acme") for _ in range(9)))
    client = api.client(OlostepCallBudget(20), gate=gate_)
    loop = asyncio.get_running_loop()
    started = loop.time()
    first = await client.scrape("https://acme.com/")
    rest = await asyncio.gather(*(client.scrape(f"https://acme.com/{i}") for i in range(8)))
    await client.aclose()
    assert first == "# Acme" and rest == ["# Acme"] * 8
    assert len(api.requests) == 10  # the 429, its retry and 8 more
    assert loop.time() - started >= 1 - SLACK_MS / 1000  # the cooldown was waited out


async def test_a_cooldown_longer_than_the_max_wait_is_still_refused(redis, web_keys, monkeypatch):
    from app.core.olostep_gate import OlostepGateClosed, provider_gate

    _defaults(monkeypatch, *OLOSTEP_PACING)
    gate_ = provider_gate(redis, "olostep")
    assert gate_ is not None
    await gate_.rate_limited(retry_after_seconds=60)
    monkeypatch.setattr(gate_, "_pace_wait", 0.5)
    with pytest.raises(OlostepGateClosed, match="rate_limited"):
        await gate_.before_call()
    assert await redis.zcard("sourcing:olostep:rate:olostep:in_flight") == 0


async def test_firecrawl_keeps_todays_spacing_with_no_minute_budget_or_cap(
    redis, web_keys, monkeypatch
):
    from app.core.olostep_gate import provider_gate

    _defaults(monkeypatch, "firecrawl_min_interval_ms")
    gate_ = provider_gate(redis, "firecrawl")
    assert gate_ is not None and gate_._in_flight is None
    pace = gate_._pace
    assert (await pace.reserve()).wait_ms == 0
    second = await pace.reserve()
    assert 6_000 - SLACK_MS <= second.wait_ms <= 6_000
    assert await redis.exists(pace.recent_key) == 0
    await gate_.rate_limited()
    with pytest.raises(RateGateDenied) as denied:
        await pace.reserve()
    assert denied.value.retry_after_ms <= 2_000  # today's 2 s
