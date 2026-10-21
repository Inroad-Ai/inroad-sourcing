"""Stage 5 pre-implementation checks on the GDELT request path, against the
real Redis gate: a request never leaves before its reserved slot; a
cancelled, expired or failed wait sends nothing; every attempt is charged.
Also: Stage 4's optional `max_retries` leaves the existing discovery, crawl
and ATS policies on their old retry behavior."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from redis.asyncio import Redis

from app.core.rate_gate import RedisRateGate
from app.core.settings import settings
from app.domain.budget import SignalBudget
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY, RateGatePolicy
from app.domain.signals import SignalFailureCode, SignalProvider
from app.domain.website_crawl import DEFAULT_CRAWL_POLICY
from app.domain.website_discovery import DEFAULT_POLICY as DEFAULT_DISCOVERY_POLICY
from app.net.fetcher import SafeFetcher
from app.services.gdelt_signals import GdeltRequest, GdeltSignalProvider
from tests.mock_transport import StreamingMockTransport, streaming_response
from tests.test_gdelt_signals import article, ok

GD = SignalProvider.GDELT
WAIT = RateGatePolicy(
    min_interval=timedelta(milliseconds=400),
    max_wait=timedelta(seconds=5),
    cooldown_after_rate_limited=timedelta(seconds=1),
)
REQUEST = GdeltRequest(domain="acme.com", company_site="acme.com", company_names=("Acme Robotics",))


class Clock:
    def __call__(self) -> float:
        return 0.0


@pytest.fixture
async def redis():
    client = Redis.from_url(settings.redis_url)
    prefix = f"test:timing:{uuid.uuid4().hex[:10]}"
    yield client, prefix
    keys = [key async for key in client.scan_iter(f"{prefix}:*")]
    if keys:
        await client.delete(*keys)
    await client.aclose()


async def _server_ms(client) -> int:
    seconds, micros = await client.time()
    return seconds * 1000 + micros // 1000


def _stamping_transport(client, arrivals: list[int]) -> StreamingMockTransport:
    class Stamping(StreamingMockTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            arrivals.append(await _server_ms(client))
            return await super().handle_async_request(request)

    return Stamping(lambda _r: ok(article("Acme Robotics raises $40M Series B")))


def _provider(gate, transport) -> GdeltSignalProvider:
    return GdeltSignalProvider(gate=gate, transport=transport, clock=lambda: datetime.now(UTC))


async def test_the_request_never_leaves_before_its_reserved_slot(redis):
    client, prefix = redis
    gate = RedisRateGate(client, GD, WAIT, key_prefix=prefix)
    await gate.reserve()  # someone else holds "now": our slot is 400 ms out
    reserved_at = await _server_ms(client)
    arrivals: list[int] = []
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=Clock())
    batch = await _provider(gate, _stamping_transport(client, arrivals)).collect(REQUEST, budget)
    assert batch.failure_code is None
    (arrived,) = arrivals
    assert arrived - reserved_at >= 400 - 20  # waited for the slot (Redis time)
    assert budget.requests_made == 1


async def test_cancelling_during_the_wait_sends_nothing(redis):
    client, prefix = redis
    gate = RedisRateGate(client, GD, WAIT, key_prefix=prefix)
    await gate.reserve()
    arrivals: list[int] = []
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=Clock())
    task = asyncio.create_task(
        _provider(gate, _stamping_transport(client, arrivals)).collect(REQUEST, budget)
    )
    await asyncio.sleep(0.1)  # inside the 400 ms wait
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.5)  # well past the slot
    assert arrivals == [] and budget.requests_made == 0


async def test_a_slot_beyond_the_deadline_sends_nothing(redis):
    client, prefix = redis
    slow = RateGatePolicy(
        min_interval=timedelta(seconds=30),
        max_wait=timedelta(seconds=60),
        cooldown_after_rate_limited=timedelta(seconds=1),
    )
    gate = RedisRateGate(client, GD, slow, key_prefix=prefix)
    await gate.reserve()  # next slot is 30 s out; GDELT's deadline is 20 s
    arrivals: list[int] = []
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=Clock())
    batch = await _provider(gate, _stamping_transport(client, arrivals)).collect(REQUEST, budget)
    assert batch.failure_code is SignalFailureCode.DEADLINE_EXCEEDED
    assert arrivals == [] and budget.requests_made == 0


async def test_a_failed_gate_sends_nothing(redis):
    client, _ = redis
    dead = Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.2)
    arrivals: list[int] = []
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=Clock())
    try:
        gate = RedisRateGate(dead, GD, WAIT)
        batch = await _provider(gate, _stamping_transport(client, arrivals)).collect(
            REQUEST, budget
        )
    finally:
        await dead.aclose()
    assert batch.failure_code is SignalFailureCode.RATE_GATE_UNAVAILABLE
    assert arrivals == [] and budget.requests_made == 0


@pytest.mark.parametrize(
    "policy", [DEFAULT_DISCOVERY_POLICY, DEFAULT_CRAWL_POLICY, DEFAULT_JOB_BOARD_POLICY]
)
async def test_existing_policies_keep_their_retries(policy):
    """Stage 4 made retries a policy option; the policies that predate it do
    not set it and must keep SafeFetcher's two retries on a 503."""
    hits: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        hits.append(str(request.url))
        return streaming_response(503)

    class Budget:
        def consume_request(self) -> None:
            pass

        def check_deadline(self) -> None:
            pass

    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handle))
    try:
        response = await fetcher.fetch("https://acme.test/x", budget=Budget())
    finally:
        await fetcher.aclose()
    assert response.status_code == 503
    assert len(hits) == 3
