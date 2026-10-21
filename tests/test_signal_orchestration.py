"""CompanySignalService end to end on real Postgres (and the real Redis gate
where pacing matters): provider isolation, partial success, skips, the
GDELT -> first-party identity dependency, lease loss, crashes, persistence
failures and cancellation. The two providers' networks are scripted (no
real request is ever made). Every test commits for real and cleans up.

The scripted first-party site is acme.test (tests/first_party_site.py), so
these tests share that domain and purge it before and after each test."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.rate_gate import RedisRateGate
from app.core.settings import settings
from app.db import signal_ingest as ingest_db
from app.db import signal_lease as lease_db
from app.db import signal_run as run_db
from app.domain.signal_outcomes import (
    CollectionStatus,
    PersistenceOutcome,
    ProviderOutcome,
    RunErrorCode,
    SignalPersistErrorCode,
    SkipReason,
)
from app.domain.signal_policy import RateGatePolicy
from app.domain.signals import SignalFailureCode, SignalProvider
from app.domain.website_discovery import PageType
from app.services import company_signals as service_module
from app.services.company_signals import CompanySignalService, SignalFlags
from tests.first_party_site import ROOT, Site, days_ago, discovery, page, rss
from tests.signal_db_helpers import counts, purge, rows
from tests.test_first_party_provider import FEED_LINK, standard_site
from tests.test_gdelt_signals import Api, article, ok

DOMAIN = "acme.test"
FP, GD = SignalProvider.FIRST_PARTY, SignalProvider.GDELT
ALL_ON = SignalFlags(collection=True, first_party=True, gdelt=True)
FP_ONLY = SignalFlags(collection=True, first_party=True, gdelt=False)
GDELT_ONLY = SignalFlags(collection=True, first_party=False, gdelt=True)
GDELT_HOST = "api.gdeltproject.org"
GDELT_TEST_HOSTS = ("https://news.example.org/%",)


class Router(httpx.AsyncBaseTransport):
    """One transport for both providers: GDELT's API host to the scripted
    GDELT, everything else to the scripted company site."""

    def __init__(self, site: Site, api: Api | None = None) -> None:
        self.site = site.transport()
        self.api = (api or Api(ok())).transport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == GDELT_HOST:
            return await self.api.handle_async_request(request)
        return await self.site.handle_async_request(request)


class OpenGate:
    def __init__(self) -> None:
        self.acquired = 0

    async def acquire(self, *, remaining_seconds: float) -> None:
        self.acquired += 1

    async def cooldown(self) -> None:
        pass


@pytest.fixture
async def env(test_database_url):
    engine = create_async_engine(test_database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def clean() -> None:
        async with engine.connect() as connection:
            await purge(connection, DOMAIN)
            await connection.execute(text("SET LOCAL session_replication_role = replica"))
            for pattern in GDELT_TEST_HOSTS:
                for table in ("signal_source_revisions", "signal_source_absences"):
                    await connection.execute(
                        text(
                            f"DELETE FROM sourcing.{table} WHERE source_item_id IN (SELECT id "
                            "FROM sourcing.signal_source_items WHERE normalized_url LIKE :p)"
                        ),
                        {"p": pattern},
                    )
                await connection.execute(
                    text("DELETE FROM sourcing.signal_source_items WHERE normalized_url LIKE :p"),
                    {"p": pattern},
                )
            await connection.commit()

    await clean()
    try:
        yield engine, factory
    finally:
        await clean()
        await engine.dispose()


async def new_claim(factory):
    async with factory() as db:
        run, _ = await run_db.create_or_get_existing(
            db, request_id=f"orch-{uuid.uuid4().hex}", domain=DOMAIN
        )
        claim = await run_db.claim_run(db, run_id=run.id, ttl=timedelta(minutes=10))
        await db.commit()
    assert claim is not None
    return claim


async def run(
    factory,
    flags: SignalFlags,
    site: Site | None = None,
    api: Api | None = None,
    *,
    gate=None,
    claim=None,
):
    async def discover(domain):
        return discovery((f"{ROOT}/blog", PageType.BLOG))

    service = CompanySignalService(
        session_factory=factory,
        flags=flags,
        gate=gate if gate is not None else OpenGate(),
        transport=Router(site or standard_site(), api),
        discover=discover,
    )
    claim = claim or await new_claim(factory)
    return await service.collect(claim), claim


def report(outcome, provider):
    return next(r for r in outcome.reports if r.provider is provider)


async def total(engine) -> dict[str, int]:
    async with engine.connect() as connection:
        return await counts(connection, DOMAIN)


# --- outcomes ---------------------------------------------------------------------------------


async def test_everything_disabled_is_a_failed_run_that_touches_nothing(env):
    engine, factory = env
    site = standard_site()
    outcome, _ = await run(factory, SignalFlags(collection=True), site)
    assert outcome.verdict.status is CollectionStatus.FAILED
    assert outcome.verdict.run_error_code is RunErrorCode.NO_PROVIDERS_ENABLED
    assert site.hits == [] and (await total(engine))["attempts"] == 0


async def test_first_party_alone_succeeds_and_records_the_company_identity(env):
    engine, factory = env
    outcome, _ = await run(factory, FP_ONLY)
    assert outcome.verdict.status is CollectionStatus.OK
    fp = report(outcome, FP)
    assert (fp.outcome, fp.persistence) == (ProviderOutcome.SUCCEEDED, PersistenceOutcome.PERSISTED)
    assert report(outcome, GD).outcome is ProviderOutcome.DISABLED
    assert (await total(engine))["signals"] == 2
    async with engine.connect() as connection:
        (state,) = await rows(
            connection,
            "SELECT company_site, company_names FROM sourcing.signal_collection_states "
            "WHERE domain = :d AND provider = 'first_party'",
            d=DOMAIN,
        )
    assert state.company_site == "acme.test" and "Acme Inc." in state.company_names
    summary = outcome.summary
    assert summary["collection_status"] == "ok"
    assert summary["requests_made"] == fp.stats.requests_made > 0
    assert {p["provider"] for p in summary["providers"]} == {"first_party", "gdelt"}


async def test_a_successful_zero_result_collection_is_ok_and_shows_it_looked(env):
    engine, factory = env
    site = (
        Site()
        .robots()
        .html(f"{ROOT}/", page(head=FEED_LINK))
        .feed(f"{ROOT}/feed.xml", rss(("Office party", f"{ROOT}/blog/p", days_ago(2), "Cake.")))
        .html(f"{ROOT}/blog", page())
    )
    outcome, _ = await run(factory, FP_ONLY, site)
    assert outcome.verdict.status is CollectionStatus.OK
    fp = report(outcome, FP)
    assert fp.stats.candidates == 0 and fp.stats.sources_read == 2 and fp.stats.items_seen == 1
    assert (await total(engine))["signals"] == 0


async def test_gdelt_failing_after_first_party_succeeds_is_partial_and_rolls_back_nothing(env):
    engine, factory = env
    outcome, _ = await run(factory, ALL_ON, api=Api(ok(raw=b"not json")))
    assert outcome.verdict.status is CollectionStatus.PARTIAL
    assert report(outcome, FP).persistence is PersistenceOutcome.PERSISTED
    gd = report(outcome, GD)
    assert (gd.outcome, gd.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.MALFORMED_CONTENT,
    )
    totals = await total(engine)
    assert totals["signals"] == 2  # first-party's batch stands
    assert totals["attempts"] == 2  # both attempts recorded


async def test_gdelt_queries_by_the_names_first_party_just_observed(env):
    _, factory = env
    api = Api(ok(article("Acme raises $40M Series B")))
    outcome, _ = await run(factory, ALL_ON, api=api)
    (hit,) = api.hits
    query = parse_qs(urlsplit(hit).query)["query"][0]
    assert query == '"Acme" sourcelang:english'  # og:site_name "Acme Inc.", suffix stripped
    assert report(outcome, GD).outcome is ProviderOutcome.SUCCEEDED
    assert outcome.verdict.status is CollectionStatus.OK


async def test_gdelt_without_any_first_party_identity_is_skipped_not_empty(env):
    _, factory = env
    api = Api(ok(article("Acme raises $40M")))
    outcome, _ = await run(factory, GDELT_ONLY, api=api)
    gd = report(outcome, GD)
    assert (gd.outcome, gd.skip_reason) == (
        ProviderOutcome.SKIPPED,
        SkipReason.IDENTITY_UNAVAILABLE,
    )
    assert api.hits == []
    assert outcome.verdict.status is CollectionStatus.FAILED
    assert outcome.verdict.run_error_code is RunErrorCode.COLLECTION_FAILED


async def test_gdelt_alone_uses_the_stored_identity_from_an_earlier_run(env):
    _, factory = env
    await run(factory, FP_ONLY)  # records the identity
    api = Api(ok(article("Acme raises $40M Series B")))
    outcome, _ = await run(factory, GDELT_ONLY, api=api)
    assert report(outcome, GD).outcome is ProviderOutcome.SUCCEEDED
    assert len(api.hits) == 1


async def test_every_provider_failing_fails_the_run_and_invalidates_nothing(env):
    engine, factory = env
    await run(factory, FP_ONLY)  # signals exist from an earlier run
    async with engine.connect() as connection:
        await connection.execute(
            text(
                "UPDATE sourcing.signal_collection_states SET last_complete_at = NULL "
                "WHERE domain = :d"
            ),
            {"d": DOMAIN},
        )
        await connection.commit()
    broken = standard_site().robots(status=500)
    outcome, _ = await run(factory, ALL_ON, broken, Api(ok(raw=b"")))
    assert outcome.verdict.status is CollectionStatus.FAILED
    assert outcome.verdict.run_error_code is RunErrorCode.COLLECTION_FAILED
    async with engine.connect() as connection:
        active = await rows(
            connection,
            "SELECT lifecycle_status FROM sourcing.company_signals WHERE domain = :d",
            d=DOMAIN,
        )
    assert [r.lifecycle_status for r in active] == ["active", "active"]


async def test_a_recent_complete_collection_is_skipped_without_a_request(env):
    _, factory = env
    await run(factory, FP_ONLY)
    site = standard_site()
    outcome, _ = await run(factory, FP_ONLY, site)
    fp = report(outcome, FP)
    assert (fp.outcome, fp.skip_reason) == (ProviderOutcome.SKIPPED, SkipReason.RECENTLY_COLLECTED)
    assert site.hits == []
    assert outcome.verdict.status is CollectionStatus.OK  # recent data exists


async def test_reused_results_are_reported_apart_from_new_collections(env):
    """A retry that finds its own earlier attempt's data, a run that finds
    another run's, and a run that collected are three different summaries."""
    _, factory = env
    first, first_claim = await run(factory, FP_ONLY)
    fp, gd = first.summary["providers"]
    assert (fp["data"], fp["data_collected_at"], gd["data"]) == ("collected", None, "none")
    assert (first.summary["providers_collected"], first.summary["providers_reused"]) == (1, 0)

    retried, _ = await run(factory, FP_ONLY, claim=first_claim)  # the same run, retried
    other, _ = await run(factory, FP_ONLY)  # a different run
    for outcome, data in ((retried, "reused_this_run"), (other, "reused_earlier_run")):
        fp = outcome.summary["providers"][0]
        assert (fp["outcome"], fp["skip_reason"], fp["data"]) == (
            "skipped",
            "recently_collected",
            data,
        )
        assert fp["data_collected_at"] is not None and fp["stats"]["requests_made"] == 0
        assert (outcome.summary["providers_collected"], outcome.summary["providers_reused"]) == (
            0,
            1,
        )
        assert outcome.summary["requests_made"] == 0


async def test_a_concurrent_run_holding_the_lease_means_skipped_in_progress(env):
    _, factory = env
    holder = await new_claim(factory)
    async with factory() as db:
        acquired = await lease_db.acquire_lease(
            db, domain=DOMAIN, provider=FP, run_id=holder.run_id, duration=timedelta(minutes=5)
        )
        await db.commit()
    assert acquired.lease is not None
    site = standard_site()
    outcome, _ = await run(factory, FP_ONLY, site)
    fp = report(outcome, FP)
    assert (fp.outcome, fp.skip_reason) == (
        ProviderOutcome.SKIPPED,
        SkipReason.COLLECTION_IN_PROGRESS,
    )
    assert site.hits == []
    assert outcome.verdict.run_error_code is RunErrorCode.COLLECTION_IN_PROGRESS


# --- failures inside a provider -------------------------------------------------------------------


async def test_a_provider_crash_is_contained_and_recorded(env, monkeypatch):
    engine, factory = env

    async def crash(self, request, budget):
        raise RuntimeError("provider bug")

    monkeypatch.setattr(service_module.FirstPartySignalProvider, "collect", crash)
    outcome, _ = await run(factory, FP_ONLY)
    fp = report(outcome, FP)
    assert (fp.outcome, fp.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.UNEXPECTED_ERROR,
    )
    assert (await total(engine))["attempts"] == 1  # the failure is on record


async def test_a_gdelt_persistence_failure_leaves_first_party_committed(env, monkeypatch):
    engine, factory = env
    real = ingest_db.apply_signal_batch

    async def flaky(db, *, lease, batch, **kwargs):
        if batch.provider is GD:
            raise RuntimeError("database blip")
        return await real(db, lease=lease, batch=batch, **kwargs)

    monkeypatch.setattr(ingest_db, "apply_signal_batch", flaky)
    outcome, _ = await run(factory, ALL_ON, api=Api(ok(article("Acme raises $40M Series B"))))
    gd = report(outcome, GD)
    assert (gd.persistence, gd.persist_error) == (
        PersistenceOutcome.PERSIST_FAILED,
        SignalPersistErrorCode.UNEXPECTED_ERROR,
    )
    assert outcome.verdict.status is CollectionStatus.PARTIAL
    assert (await total(engine))["signals"] == 2  # first-party only


async def test_a_lease_taken_over_mid_collection_means_nothing_is_written(env, monkeypatch):
    """Another worker takes the lease while first-party is still collecting:
    the batch's write is fenced out whole."""
    engine, factory = env
    real = service_module.FirstPartySignalProvider.collect

    async def collect_then_lose_lease(self, request, budget):
        batch = await real(self, request, budget)
        async with factory() as db:
            await db.execute(
                text(
                    "UPDATE sourcing.signal_collection_states SET lease_expires_at = "
                    "clock_timestamp() - interval '1 second' WHERE domain = :d"
                ),
                {"d": DOMAIN},
            )
            other = await run_db.create_or_get_existing(
                db, request_id=f"thief-{uuid.uuid4().hex}", domain=DOMAIN
            )
            await lease_db.acquire_lease(
                db, domain=DOMAIN, provider=FP, run_id=other[0].id, duration=timedelta(minutes=5)
            )
            await db.commit()
        return batch

    monkeypatch.setattr(service_module.FirstPartySignalProvider, "collect", collect_then_lose_lease)
    outcome, _ = await run(factory, FP_ONLY)
    fp = report(outcome, FP)
    assert (fp.persistence, fp.persist_error) == (
        PersistenceOutcome.PERSIST_FAILED,
        SignalPersistErrorCode.LEASE_LOST,
    )
    totals = await total(engine)
    assert (totals["signals"], totals["attempts"]) == (0, 0)


async def test_cancelling_a_run_mid_collection_writes_nothing(env):
    engine, factory = env
    site = standard_site()

    class StallOnFeed(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if request.url.path == "/feed.xml":
                await asyncio.sleep(30)
            return await Router(site).handle_async_request(request)

    service = CompanySignalService(
        session_factory=factory,
        flags=FP_ONLY,
        gate=OpenGate(),
        transport=StallOnFeed(),
        discover=lambda domain: _discovery(),
    )
    task = asyncio.create_task(service.collect(await new_claim(factory)))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    totals = await total(engine)
    assert (totals["signals"], totals["attempts"]) == (0, 0)
    # The lease was handed back: the next run is not turned away as
    # collection_in_progress until it would have expired.
    other = await new_claim(factory)
    async with factory() as db:
        acquired = await lease_db.acquire_lease(
            db, domain=DOMAIN, provider=FP, run_id=other.run_id, duration=timedelta(minutes=5)
        )
        await db.rollback()
    assert acquired.lease is not None


async def test_an_infrastructure_error_costs_one_provider_not_the_run(env, monkeypatch):
    """GDELT's lease cannot be taken (a database error) after first-party
    committed: first-party's result and the run's report survive."""
    engine, factory = env
    real = lease_db.acquire_lease

    async def flaky(db, *, provider, **kwargs):
        if provider is GD:
            raise ConnectionError("pool exhausted at db.internal:5432")
        return await real(db, provider=provider, **kwargs)

    monkeypatch.setattr(lease_db, "acquire_lease", flaky)
    outcome, _ = await run(factory, ALL_ON, api=Api(ok(article("Acme raises $40M Series B"))))
    assert report(outcome, FP).persistence is PersistenceOutcome.PERSISTED
    gd = report(outcome, GD)
    assert (gd.outcome, gd.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.UNEXPECTED_ERROR,
    )
    assert outcome.verdict.status is CollectionStatus.PARTIAL
    assert [p["provider"] for p in outcome.summary["providers"]] == ["first_party", "gdelt"]
    assert (await total(engine))["signals"] == 2


async def test_failed_collections_whose_attempt_records_fail_are_collection_failed(
    env, monkeypatch
):
    """Nothing was collected, so the run did not fail to *save* signals."""
    _, factory = env

    async def broken(db, **kwargs):
        raise RuntimeError("database blip")

    monkeypatch.setattr(ingest_db, "apply_signal_batch", broken)
    site = Site().status(f"{ROOT}/", 503)
    outcome, _ = await run(factory, ALL_ON, site, api=Api(ok(raw=b"not json")))
    for provider in (FP, GD):
        r = report(outcome, provider)
        if r.outcome is ProviderOutcome.FAILED:
            assert (r.persistence, r.persist_error) == (PersistenceOutcome.NOT_ATTEMPTED, None)
    assert outcome.verdict.run_error_code is not RunErrorCode.PERSISTENCE_FAILED


async def test_crash_logs_carry_no_exception_text(env, monkeypatch, caplog):
    from app.core.logging import JsonFormatter

    _, factory = env

    async def crash(self, request, budget):
        raise RuntimeError("secret https://private.example/x")

    monkeypatch.setattr(service_module.FirstPartySignalProvider, "collect", crash)
    caplog.set_level("INFO")
    await run(factory, FP_ONLY)
    formatted = [JsonFormatter().format(record) for record in caplog.records]
    assert any("signals.provider_crashed" in line for line in formatted)
    assert not any("secret" in line or "private.example" in line for line in formatted)


async def _discovery():
    return discovery((f"{ROOT}/blog", PageType.BLOG))


# --- pacing through orchestration ---------------------------------------------------------------


@pytest.fixture
async def redis_gate():
    client = Redis.from_url(settings.redis_url)
    prefix = f"test:orch:{uuid.uuid4().hex[:10]}"
    policy = RateGatePolicy(
        min_interval=timedelta(milliseconds=500),
        max_wait=timedelta(seconds=5),
        cooldown_after_rate_limited=timedelta(seconds=1),
    )
    gate = RedisRateGate(client, GD, policy, key_prefix=prefix)
    yield client, gate
    keys = [key async for key in client.scan_iter(f"{prefix}:*")]
    if keys:
        await client.delete(*keys)
    await client.aclose()


async def test_orchestrated_gdelt_waits_for_its_reserved_slot(env, redis_gate):
    _, factory = env
    client, gate = redis_gate
    arrivals: list[int] = []

    class Stamping(Api):
        def transport(self):
            inner = super().transport()
            handle = inner.handle_async_request

            async def stamped(request):
                seconds, micros = await client.time()
                arrivals.append(seconds * 1000 + micros // 1000)
                return await handle(request)

            inner.handle_async_request = stamped  # type: ignore[method-assign]
            return inner

    await gate.reserve()  # another worker's request holds the current slot
    seconds, micros = await client.time()
    reserved_at = seconds * 1000 + micros // 1000
    outcome, _ = await run(
        factory, ALL_ON, api=Stamping(ok(article("Acme raises $40M Series B"))), gate=gate
    )
    assert report(outcome, GD).outcome is ProviderOutcome.SUCCEEDED
    (arrived,) = arrivals
    assert arrived - reserved_at >= 500 - 20


async def test_cancelling_while_gdelt_waits_keeps_first_party_and_sends_nothing(env, redis_gate):
    engine, factory = env
    _, gate = redis_gate
    for _ in range(4):
        await gate.reserve()  # queue is ~2 s deep
    api = Api(ok(article("Acme raises $40M Series B")))

    async def discover(domain):
        return discovery((f"{ROOT}/blog", PageType.BLOG))

    service = CompanySignalService(
        session_factory=factory,
        flags=ALL_ON,
        gate=gate,
        transport=Router(standard_site(), api),
        discover=discover,
    )
    task = asyncio.create_task(service.collect(await new_claim(factory)))
    for _ in range(100):  # until first-party has committed
        await asyncio.sleep(0.05)
        if (await total(engine))["attempts"] == 1:
            break
    await asyncio.sleep(0.2)  # GDELT is now waiting on its slot
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(2.5)  # past the slot it would have used
    assert api.hits == []
    assert (await total(engine))["signals"] == 2  # first-party's commit stands


async def test_gdelt_enabled_without_a_gate_never_runs_ungated(env):
    _, factory = env
    await run(factory, FP_ONLY)  # identity is known
    api = Api(ok(article("Acme raises $40M Series B")))

    service = CompanySignalService(
        session_factory=factory, flags=GDELT_ONLY, gate=None, transport=Router(standard_site(), api)
    )
    outcome = await service.collect(await new_claim(factory))
    gd = report(outcome, GD)
    assert (gd.outcome, gd.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.RATE_GATE_UNAVAILABLE,
    )
    assert api.hits == []
