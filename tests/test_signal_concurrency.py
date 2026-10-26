"""Signal persistence through SEPARATE connections with real commits - what
production does. Covers concurrent lease acquisition and run claims, a
takeover racing an in-flight batch (fencing), concurrent duplicate and
competing deliveries, durability across connections, rollback on injected
failures and timeouts, and timeout isolation on pooled connections.
Every test commits for real and purges its own domain afterwards."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import signal_ingest as ingest_db
from app.db import signal_lease as lease_db
from app.db import signal_lifecycle as lifecycle_db
from app.db import signal_run as run_db
from app.domain.job_board import PersistencePolicy
from app.domain.signal_batch import SignalApplyStatus
from app.domain.signal_outcomes import SignalPersistErrorCode
from tests.signal_db_helpers import (
    FP,
    LEASE,
    ago,
    batch,
    claim,
    counts,
    fresh_domain,
    gone,
    item,
    observed,
    purge,
    rows,
)

EMPTY = {
    "items": 0,
    "revisions": 0,
    "signals": 0,
    "evidence": 0,
    "events": 0,
    "absences": 0,
    "attempts": 0,
}


class Harness:
    def __init__(self, engine) -> None:
        self.engine = engine
        self.factory = async_sessionmaker(engine, expire_on_commit=False)
        self.domains: list[str] = []

    def domain(self) -> str:
        domain = fresh_domain()
        self.domains.append(domain)
        return domain

    async def run(self, domain: str):
        async with self.factory() as db:
            run, _ = await run_db.create_or_get_existing(
                db, request_id=f"req-{fresh_domain()}", domain=domain
            )
            await db.commit()
            return run.id

    async def acquire(self, domain: str, run_id, duration: timedelta = LEASE):
        async with self.factory() as db:
            acquired = await lease_db.acquire_lease(
                db, domain=domain, provider=FP, run_id=run_id, duration=duration
            )
            await db.commit()
            return acquired

    async def lease(self, domain: str, duration: timedelta = LEASE):
        acquired = await self.acquire(domain, await self.run(domain), duration)
        assert acquired.lease is not None
        return acquired.lease

    async def apply(self, lease, the_batch, **kwargs):
        async with self.factory() as db:
            report = await ingest_db.apply_signal_batch(db, lease=lease, batch=the_batch, **kwargs)
            await db.commit()
            return report

    async def counts(self, domain: str) -> dict[str, int]:
        async with self.engine.connect() as connection:  # a connection nobody wrote with
            return await counts(connection, domain)

    async def sql(self, statement: str, **params):
        async with self.engine.connect() as connection:
            await connection.execute(text(statement), params)
            await connection.commit()

    async def cleanup(self) -> None:
        async with self.engine.connect() as connection:
            for domain in self.domains:
                await purge(connection, domain)
            await connection.commit()


@pytest.fixture
async def harness(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = Harness(engine)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


def funding_batch(domain, *, path="news/series-b", revision="r1", at=None):
    page = item(domain, path, revision=revision, at=at)
    return batch(domain, observed(page, claim(page, domain)))


# --- leases and claims under contention ----------------------------------------------


async def test_concurrent_acquisitions_grant_exactly_one_lease(harness):
    domain = harness.domain()
    runs = [await harness.run(domain) for _ in range(8)]
    results = await asyncio.gather(*(harness.acquire(domain, run_id) for run_id in runs))
    granted = [result.lease for result in results if result.lease is not None]
    assert len(granted) == 1
    holders = {result.holder_run_id for result in results}
    assert holders == {granted[0].run_id}


async def test_concurrent_claims_of_one_run_grant_exactly_one(harness):
    domain = harness.domain()
    run_id = await harness.run(domain)

    async def claim_once():
        async with harness.factory() as db:
            claimed = await run_db.claim_run(db, run_id=run_id, ttl=LEASE)
            await db.commit()
            return claimed

    claims = await asyncio.gather(*(claim_once() for _ in range(8)))
    assert len([c for c in claims if c is not None]) == 1


async def test_a_takeover_waits_for_an_in_flight_batch_which_then_stands(harness, monkeypatch):
    """The holder verified its lease under the row lock; the takeover needs
    that lock, so it lands strictly after the batch commits - even though the
    lease expired while the batch was writing."""
    domain = harness.domain()
    holder = await harness.lease(domain, duration=timedelta(milliseconds=300))
    locked = asyncio.Event()
    takeover_done = asyncio.Event()
    takeover_finished_while_batch_held_lock: list[bool] = []
    real = ingest_db._record_attempt

    async def slow_record_attempt(*args, **kwargs):
        locked.set()  # the state row is locked by now
        await asyncio.sleep(0.6)  # outlive the lease while holding the lock
        takeover_finished_while_batch_held_lock.append(takeover_done.is_set())
        return await real(*args, **kwargs)

    monkeypatch.setattr(ingest_db, "_record_attempt", slow_record_attempt)

    async def takeover():
        await locked.wait()
        await asyncio.sleep(0.4)  # the holder's lease has now expired; its lock has not
        result = await harness.acquire(domain, await harness.run(domain))
        takeover_done.set()
        return result

    report, taken = await asyncio.gather(harness.apply(holder, funding_batch(domain)), takeover())
    assert report.status is SignalApplyStatus.APPLIED
    assert takeover_finished_while_batch_held_lock == [False]
    assert taken.lease is not None and taken.lease.epoch == holder.epoch + 1
    assert (await harness.counts(domain))["signals"] == 1


async def test_a_stale_worker_writes_nothing_after_a_takeover(harness):
    domain = harness.domain()
    stale = await harness.lease(domain)
    await harness.sql(
        "UPDATE sourcing.signal_collection_states "
        "SET lease_expires_at = clock_timestamp() - interval '1s' WHERE domain = :d",
        d=domain,
    )
    fresh = await harness.lease(domain)
    with pytest.raises(lease_db.LeaseLostError):
        await harness.apply(stale, funding_batch(domain))
    assert await harness.counts(domain) == EMPTY
    assert (await harness.apply(fresh, funding_batch(domain))).status is SignalApplyStatus.APPLIED


async def test_concurrent_duplicate_deliveries_apply_once(harness):
    domain = harness.domain()
    lease = await harness.lease(domain)
    the_batch = funding_batch(domain)
    reports = await asyncio.gather(*(harness.apply(lease, the_batch) for _ in range(5)))
    statuses = sorted(report.status.value for report in reports)
    assert statuses == ["already_applied"] * 4 + ["applied"]
    totals = await harness.counts(domain)
    assert (totals["signals"], totals["evidence"], totals["events"], totals["attempts"]) == (
        1,
        1,
        1,
        1,
    )


async def test_competing_runs_for_one_pair_converge_without_duplicates(harness):
    """Runs one after another (each must hold the lease), all reporting the
    same claim from overlapping revisions: one signal, one evidence row per
    revision, one creation event."""
    domain = harness.domain()

    async def run_once(revision: str, hours: float):
        while True:
            acquired = await harness.acquire(domain, await harness.run(domain))
            if acquired.lease is not None:
                return await harness.apply(
                    acquired.lease,
                    funding_batch(domain, revision=revision, at=ago(hours)),
                    release_lease=True,
                )
            await asyncio.sleep(0.01)

    await asyncio.gather(run_once("r1", 5), run_once("r2", 4), run_once("r1", 3), run_once("r2", 2))
    totals = await harness.counts(domain)
    assert (totals["signals"], totals["revisions"], totals["evidence"]) == (1, 2, 2)
    assert totals["attempts"] == 4
    events = await harness_events(harness, domain)
    assert [event.to_status for event in events] == ["active"]


async def harness_events(harness, domain):
    async with harness.engine.connect() as connection:
        return await rows(
            connection,
            "SELECT e.to_status FROM sourcing.signal_status_events e "
            "JOIN sourcing.company_signals s ON s.id = e.signal_id WHERE s.domain = :d",
            d=domain,
        )


async def test_different_providers_state_rows_do_not_block_each_other(harness):
    """Two domains applying at the same time: separate state rows, no waits."""
    first, second = harness.domain(), harness.domain()
    leases = [await harness.lease(first), await harness.lease(second)]
    reports = await asyncio.gather(
        harness.apply(leases[0], funding_batch(first)),
        harness.apply(leases[1], funding_batch(second)),
    )
    assert all(report.status is SignalApplyStatus.APPLIED for report in reports)


# --- durability and atomicity ---------------------------------------------------------------


async def test_a_committed_batch_is_visible_to_another_connection(harness):
    domain = harness.domain()
    await harness.apply(await harness.lease(domain), funding_batch(domain))
    totals = await harness.counts(domain)
    assert (totals["items"], totals["signals"], totals["evidence"]) == (1, 1, 1)


@pytest.mark.parametrize(
    ("module", "step"),
    [
        (ingest_db, "_record_attempt"),
        (ingest_db, "observe_source"),
        (ingest_db, "observe_claim"),
        (ingest_db, "_record_gone"),
        (ingest_db, "_apply_claim_absence"),
        (ingest_db, "_update_state"),
        (lifecycle_db, "record_event"),
    ],
)
async def test_a_failure_at_any_step_leaves_nothing(harness, monkeypatch, module, step):
    domain = harness.domain()
    seeded = await harness.lease(domain)
    old = item(domain, "news/old", at=ago(60))
    await harness.apply(
        seeded, batch(domain, observed(old, claim(old, domain))), release_lease=True
    )
    before = await harness.counts(domain)
    lease = await harness.lease(domain)

    async def boom(*args, **kwargs):
        raise RuntimeError("injected")

    monkeypatch.setattr(module, step, boom)
    page = item(domain, revision="r2")
    the_batch = batch(
        domain, observed(page, claim(page, domain)), gone_=(gone(domain, "news/old", at=ago(1)),)
    )
    with pytest.raises(RuntimeError):
        await harness.apply(lease, the_batch)
    assert await harness.counts(domain) == before
    async with harness.engine.connect() as connection:
        (state,) = await rows(
            connection,
            "SELECT last_attempt_run_id FROM sourcing.signal_collection_states WHERE domain = :d",
            d=domain,
        )
    assert state.last_attempt_run_id == seeded.run_id  # untouched by the failed batch


async def test_a_lock_timeout_fails_cleanly_and_the_retry_applies(harness):
    domain = harness.domain()
    lease = await harness.lease(domain)
    async with harness.engine.connect() as blocker:
        await blocker.execute(
            text("SELECT 1 FROM sourcing.signal_collection_states WHERE domain = :d FOR UPDATE"),
            {"d": domain},
        )
        policy = PersistencePolicy(lock_timeout=timedelta(milliseconds=200))
        with pytest.raises(DBAPIError) as failure:
            await harness.apply(lease, funding_batch(domain), persistence=policy)
        await blocker.rollback()
    code, sqlstate = ingest_db.classify_signal_persist_error(failure.value)
    assert (code, sqlstate) == (SignalPersistErrorCode.LOCK_TIMEOUT, "55P03")
    assert await harness.counts(domain) == EMPTY
    assert (await harness.apply(lease, funding_batch(domain))).status is SignalApplyStatus.APPLIED


async def test_a_statement_timeout_fails_cleanly(harness, monkeypatch):
    domain = harness.domain()
    lease = await harness.lease(domain)
    real = ingest_db.observe_source

    async def slow(db, *args, **kwargs):
        await db.execute(text("SELECT pg_sleep(1)"))
        return await real(db, *args, **kwargs)

    monkeypatch.setattr(ingest_db, "observe_source", slow)
    policy = PersistencePolicy(statement_timeout=timedelta(milliseconds=200))
    with pytest.raises(DBAPIError) as failure:
        await harness.apply(lease, funding_batch(domain), persistence=policy)
    code, _ = ingest_db.classify_signal_persist_error(failure.value)
    assert code is SignalPersistErrorCode.STATEMENT_TIMEOUT
    assert await harness.counts(domain) == EMPTY


async def test_history_guard_errors_carry_no_row_data(harness):
    domain = harness.domain()
    await harness.apply(await harness.lease(domain), funding_batch(domain))
    with pytest.raises(DBAPIError) as failure:
        await harness.sql(
            "UPDATE sourcing.signal_evidence SET excerpt = 'x' WHERE signal_id IN "
            "(SELECT id FROM sourcing.company_signals WHERE domain = :d)",
            d=domain,
        )
    message = str(failure.value.orig)
    assert "signal_evidence" in message
    assert "Series B" not in message.split("[SQL:")[0]
    code, sqlstate = ingest_db.classify_signal_persist_error(failure.value)
    assert (code, sqlstate) == (SignalPersistErrorCode.DATABASE_ERROR, "55000")


async def test_transaction_limits_never_leak_to_the_next_pooled_session(
    test_database_url, monkeypatch
):
    """One pooled connection: the batch's SET LOCAL limits end with its
    transaction, whether it committed or rolled back."""
    engine = create_async_engine(test_database_url, pool_size=1, max_overflow=0)
    harness = Harness(engine)
    try:
        domain = harness.domain()
        lease = await harness.lease(domain)
        policy = PersistencePolicy(
            lock_timeout=timedelta(milliseconds=1234), statement_timeout=timedelta(seconds=7)
        )

        async def settings():
            async with harness.factory() as db:
                return (
                    await db.scalar(text("SHOW lock_timeout")),
                    await db.scalar(text("SHOW statement_timeout")),
                )

        baseline = await settings()
        await harness.apply(lease, funding_batch(domain), persistence=policy)
        assert await settings() == baseline

        async def boom(*args, **kwargs):
            raise RuntimeError("injected")

        monkeypatch.setattr(ingest_db, "_already_applied", boom)  # after the limits are set
        with pytest.raises(RuntimeError):
            await harness.apply(lease, funding_batch(domain, revision="r2"), persistence=policy)
        assert await settings() == baseline
    finally:
        await harness.cleanup()
        await engine.dispose()
