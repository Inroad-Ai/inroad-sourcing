"""GDELT across real services: the provider paced by the real Redis gate
(concurrent workers cannot bypass it), and its batches through real
persistence (metadata-only provenance survives storage, source-level
deduplication, providers isolated from each other)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from redis.asyncio import Redis

from app.core.rate_gate import RedisRateGate
from app.core.settings import settings
from app.db import signal_ingest as ingest_db
from app.db import signal_lease as lease_db
from app.domain.budget import SignalBudget
from app.domain.signal_batch import SignalApplyStatus
from app.domain.signal_freshness import CurrencyBlocker, CurrencyInput, assess_currency
from app.domain.signal_lifecycle import SignalLifecycleStatus
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY, RateGatePolicy
from app.domain.signals import EvidenceCheck, SignalFailureCode, SignalProvider, SignalType
from app.services.gdelt_signals import GdeltRequest, GdeltSignalProvider
from tests.mock_transport import streaming_response
from tests.signal_db_helpers import (
    LEASE,
    batch,
    claim,
    counts,
    fresh_domain,
    item,
    leased,
    new_run,
    observed,
    rows,
)
from tests.test_gdelt_signals import Api, Clock, article, ok

GD = SignalProvider.GDELT
GATE = RateGatePolicy(
    min_interval=timedelta(milliseconds=300),
    max_wait=timedelta(seconds=2),
    cooldown_after_rate_limited=timedelta(seconds=1),
)


def _now() -> datetime:
    return datetime.now(UTC)


def _request(domain: str) -> GdeltRequest:
    return GdeltRequest(domain=domain, company_site=domain, company_names=("Acme Robotics",))


async def _collect(domain: str, api: Api, gate) -> object:
    provider = GdeltSignalProvider(gate=gate, transport=api.transport(), clock=_now)
    return await provider.collect(
        _request(domain), SignalBudget(DEFAULT_SIGNAL_POLICY, clock=Clock())
    )


# --- pacing with the real gate ---------------------------------------------------------------


@pytest.fixture
async def gate_prefix():
    client = Redis.from_url(settings.redis_url)
    prefix = f"test:gdelt:{uuid.uuid4().hex[:10]}"
    yield prefix
    keys = [key async for key in client.scan_iter(f"{prefix}:*")]
    if keys:
        await client.delete(*keys)
    await client.aclose()


async def test_concurrent_workers_are_paced_by_the_shared_gate(gate_prefix):
    """Two workers, two Redis connections, two companies, one provider: their
    requests reach GDELT at least one interval apart (by Redis time)."""
    clients = [Redis.from_url(settings.redis_url) for _ in range(2)]
    arrivals: list[int] = []

    async def stamp() -> None:
        seconds, micros = await clients[0].time()
        arrivals.append(seconds * 1000 + micros // 1000)

    def responder():
        return ok(article("Acme Robotics raises $40M"))

    apis = [Api(responder), Api(responder)]
    for api in apis:
        original = api.transport

        def transport(original=original):
            inner = original()
            handle = inner.handle_async_request

            async def stamped(request):
                await stamp()
                return await handle(request)

            inner.handle_async_request = stamped  # type: ignore[method-assign]
            return inner

        api.transport = transport  # type: ignore[method-assign]

    try:
        gates = [RedisRateGate(c, GD, GATE, key_prefix=gate_prefix) for c in clients]
        batches = await asyncio.gather(
            *(
                _collect(f"w{i}.test", api, g)
                for i, (api, g) in enumerate(zip(apis, gates, strict=True))
            )
        )
    finally:
        for client in clients:
            await client.aclose()
    assert all(b.outcome is ProviderOutcome.SUCCEEDED for b in batches)
    assert len(arrivals) == 2
    assert abs(arrivals[1] - arrivals[0]) >= 300 - 20


async def test_a_429_cools_every_worker_down(gate_prefix):
    clients = [Redis.from_url(settings.redis_url) for _ in range(2)]
    try:
        first = RedisRateGate(clients[0], GD, GATE, key_prefix=gate_prefix)
        second = RedisRateGate(clients[1], GD, GATE, key_prefix=gate_prefix)
        limited = await _collect("a.test", Api(streaming_response(429)), first)
        assert limited.failure_code is SignalFailureCode.RATE_LIMITED
        other_api = Api(ok(article("Acme Robotics raises $40M")))
        blocked = await _collect("b.test", other_api, second)
        assert blocked.failure_code is SignalFailureCode.RATE_LIMITED
        assert other_api.hits == []  # the other worker never sent
    finally:
        for client in clients:
            await client.aclose()


async def test_no_redis_no_request():
    unreachable = Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.2)
    api = Api(ok(article("Acme Robotics raises $40M")))
    try:
        result = await _collect("a.test", api, RedisRateGate(unreachable, GD, GATE))
    finally:
        await unreachable.aclose()
    assert result.failure_code is SignalFailureCode.RATE_GATE_UNAVAILABLE
    assert api.hits == []


# --- persistence compatibility -------------------------------------------------------------------


class _OpenGate:
    async def acquire(self, *, remaining_seconds: float) -> None:
        return None

    async def cooldown(self) -> None:
        return None


async def _gdelt_lease(db, domain):
    acquired = await lease_db.acquire_lease(
        db, domain=domain, provider=GD, run_id=await new_run(db, domain), duration=LEASE
    )
    assert acquired.lease is not None
    return acquired.lease


async def test_a_gdelt_batch_persists_as_metadata_only_and_is_never_current(db_session):
    domain = fresh_domain()
    result = await _collect(
        domain, Api(ok(article("Acme Robotics raises $40M Series B"))), _OpenGate()
    )
    report = await ingest_db.apply_signal_batch(
        db_session, lease=await _gdelt_lease(db_session, domain), batch=result, release_lease=True
    )
    assert (report.status, report.signals_created) == (SignalApplyStatus.APPLIED, 1)
    (stored,) = await rows(
        db_session,
        "SELECT signal_type, claim_source, evidence_check, independent_verification, "
        "publisher_relation, lifecycle_status FROM sourcing.company_signals WHERE domain = :d",
        d=domain,
    )
    assert tuple(stored) == (
        "funding",
        "third_party_report",
        "provider_metadata_only",
        "unverified",
        "third_party",
        "active",
    )
    (revision,) = await rows(
        db_session,
        "SELECT r.published_at, r.provider_seen_at, r.kind FROM sourcing.signal_source_revisions r "
        "JOIN sourcing.signal_source_items i ON i.id = r.source_item_id "
        "WHERE i.provider = 'gdelt' AND i.normalized_url = 'https://news.example.org/a' "
        "ORDER BY r.created_at DESC LIMIT 1",
    )
    assert revision.published_at is None and revision.provider_seen_at is not None
    assert revision.kind == "news_index_record"
    currency = assess_currency(
        CurrencyInput(
            signal_type=SignalType.FUNDING,
            lifecycle_status=SignalLifecycleStatus.ACTIVE,
            evidence_check=EvidenceCheck(stored.evidence_check),
        ),
        now=_now(),
    )
    assert CurrencyBlocker.EVIDENCE_NOT_CHECKED in currency.blockers


async def test_the_same_record_seen_again_is_one_source_and_one_signal(db_session):
    domain = fresh_domain()
    for _ in range(2):
        result = await _collect(
            domain, Api(ok(article("Acme Robotics raises $40M Series B"))), _OpenGate()
        )
        await ingest_db.apply_signal_batch(
            db_session,
            lease=await _gdelt_lease(db_session, domain),
            batch=result,
            release_lease=True,
        )
    (signals,) = await rows(
        db_session, "SELECT count(*) FROM sourcing.company_signals WHERE domain = :d", d=domain
    )
    assert signals[0] == 1


async def test_a_failed_gdelt_run_leaves_first_party_untouched(db_session):
    domain = fresh_domain()
    page = item(domain)
    await ingest_db.apply_signal_batch(
        db_session,
        lease=await leased(db_session, domain),
        batch=batch(domain, observed(page, claim(page, domain))),
        release_lease=True,
    )
    before = await counts(db_session, domain)
    failed = await _collect(domain, Api(ok(raw=b"not json")), _OpenGate())
    assert failed.outcome is ProviderOutcome.FAILED
    await ingest_db.apply_signal_batch(
        db_session, lease=await _gdelt_lease(db_session, domain), batch=failed, release_lease=True
    )
    after = await counts(db_session, domain)
    assert {k: v for k, v in after.items() if k != "attempts"} == {
        k: v for k, v in before.items() if k != "attempts"
    }
    states = await rows(
        db_session,
        "SELECT provider, last_attempt_outcome, consecutive_failures "
        "FROM sourcing.signal_collection_states WHERE domain = :d ORDER BY provider",
        d=domain,
    )
    assert [tuple(s) for s in states] == [("first_party", "succeeded", 0), ("gdelt", "failed", 1)]
