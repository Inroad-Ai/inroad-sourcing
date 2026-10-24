"""PersistingJobScanSink against a real Postgres through SEPARATE connections.

The other ingestion tests share one session and transaction, so they cannot
tell a committed write from an uncommitted one, or a rolled-back transaction
from one that never ran. These do: every assertion reads through a different
connection from the one that wrote, which is exactly what production does.

Covered: durability (writes visible to another connection), atomicity (a
failure at any step leaves nothing, not even updates to existing rows),
redaction (database errors never reach the log with scraped content), and the
lock/statement timeouts (controlled failure, nothing written, retry works).
Rows are committed for real, so every test removes what it created."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db import job_ingest as job_ingest_db
from app.db import research_run as research_run_db
from app.db.research_run import ResearchRunClaim
from app.domain.job_board import (
    ApplyStatus,
    BoardRef,
    JobProvider,
    NormalizedJob,
    PersistencePolicy,
    PersistErrorCode,
)
from app.jobs.job_scan_sink import PersistingJobScanSink
from tests.ats_helpers import T0, at, discovered, job, scan

TABLES = {
    "boards": "SELECT count(*) FROM sourcing.job_boards WHERE board_token = :token",
    "scans": (
        "SELECT count(*) FROM sourcing.job_board_scans s "
        "JOIN sourcing.job_boards b ON b.id = s.board_id WHERE b.board_token = :token"
    ),
    "postings": (
        "SELECT count(*) FROM sourcing.job_postings p "
        "JOIN sourcing.job_boards b ON b.id = p.board_id WHERE b.board_token = :token"
    ),
    "links": (
        "SELECT count(*) FROM sourcing.domain_job_boards d "
        "JOIN sourcing.job_boards b ON b.id = d.board_id WHERE b.board_token = :token"
    ),
}


class Harness:
    """A real engine, a session factory over it, and a way to read what has
    actually been committed."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.factory = async_sessionmaker(engine, expire_on_commit=False)
        self.tokens: list[str] = []
        self.run_ids: list[uuid.UUID] = []

    def ref(self, provider: JobProvider = JobProvider.GREENHOUSE) -> BoardRef:
        ref = BoardRef(provider, f"dur-{uuid.uuid4().hex[:10]}")
        self.tokens.append(ref.token)
        return ref

    async def run_id(self) -> uuid.UUID:
        async with self.factory() as session:
            run, _ = await research_run_db.create_or_get_existing(
                session,
                caller_service="inroad-api",
                request_id=f"dur-{uuid.uuid4().hex}",
                domain="durability.test",
            )
        self.run_ids.append(run.id)
        return run.id

    async def claim(self) -> ResearchRunClaim:
        """A run held by this test's worker, as a real sink always has."""
        run_id = await self.run_id()
        async with self.factory() as session:
            claim = await research_run_db.claim_run(
                session, run_id=run_id, ttl=timedelta(minutes=10), max_attempts=3
            )
        assert claim is not None
        return claim

    async def sink(self, **kwargs) -> PersistingJobScanSink:
        return PersistingJobScanSink(
            session_factory=self.factory, claim=await self.claim(), **kwargs
        )

    async def counts(self, ref: BoardRef) -> dict[str, int]:
        async with self.engine.connect() as connection:  # a connection nobody wrote with
            return {
                name: await connection.scalar(text(sql), {"token": ref.token})
                for name, sql in TABLES.items()
            }

    async def titles(self, ref: BoardRef) -> dict[str, str]:
        async with self.engine.connect() as connection:
            rows = await connection.execute(
                text(
                    "SELECT p.external_id, p.title FROM sourcing.job_postings p "
                    "JOIN sourcing.job_boards b ON b.id = p.board_id WHERE b.board_token = :token"
                ),
                {"token": ref.token},
            )
            return {external_id: title for external_id, title in rows}

    async def cleanup(self) -> None:
        async with self.engine.connect() as connection:
            for token in self.tokens:
                await connection.execute(
                    text("DELETE FROM sourcing.job_boards WHERE board_token = :t"), {"t": token}
                )
            for run_id in self.run_ids:
                await connection.execute(
                    text("DELETE FROM sourcing.research_runs WHERE id = :i"), {"i": run_id}
                )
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


EMPTY = {"boards": 0, "scans": 0, "postings": 0, "links": 0}


# --- durability -----------------------------------------------------------------


async def test_a_successful_accept_is_visible_to_another_connection(harness):
    ref = harness.ref()
    sink = await harness.sink()

    report = await sink.accept(discovered(ref), scan([job("1"), job("2")], observed_at=T0, ref=ref))

    assert report.status is ApplyStatus.APPLIED and report.jobs_upserted == 2
    assert await harness.counts(ref) == {"boards": 1, "scans": 1, "postings": 2, "links": 1}


async def test_each_board_commits_independently_of_the_others(harness):
    good, bad = harness.ref(), harness.ref(JobProvider.LEVER)
    sink = await harness.sink()
    poisoned = NormalizedJob(
        external_id="1", title="a\x00b", source_url="https://x.com/1", content_hash="h"
    )

    ok = await sink.accept(discovered(good), scan([job("1")], observed_at=T0, ref=good))
    failed = await sink.accept(discovered(bad), scan([poisoned], observed_at=T0, ref=bad))

    assert (ok.status, failed.status) == (ApplyStatus.APPLIED, ApplyStatus.PERSIST_FAILED)
    assert (await harness.counts(good))["postings"] == 1  # unaffected by the other board's failure
    assert await harness.counts(bad) == EMPTY


# --- atomicity ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "failing_step",
    [
        "_upsert_association",
        "_apply_presence",
        "_stamp_checked",
        "_apply_absence",
        "_update_board_clock",
    ],
)
async def test_a_failure_at_any_step_leaves_no_partial_rows(harness, monkeypatch, failing_step):
    """A COMPLETE first scan reaches every step. Each is made to fail after
    the earlier ones have already written inside the same transaction."""
    ref = harness.ref()
    sink = await harness.sink()

    async def boom(*args, **kwargs):
        raise RuntimeError("injected")

    monkeypatch.setattr(job_ingest_db, failing_step, boom)
    report = await sink.accept(discovered(ref), scan([job("1")], observed_at=T0, ref=ref))

    assert report.status is ApplyStatus.PERSIST_FAILED
    assert report.error_code is PersistErrorCode.UNEXPECTED_ERROR
    assert await harness.counts(ref) == EMPTY  # board, scan, link, postings: all rolled back


async def test_a_failure_does_not_leave_half_applied_updates_to_existing_rows(harness, monkeypatch):
    ref = harness.ref()
    baseline = await (await harness.sink()).accept(
        discovered(ref), scan([job("1", "Baseline"), job("2", "Other")], observed_at=T0, ref=ref)
    )
    assert baseline.status is ApplyStatus.APPLIED
    before = await harness.counts(ref)

    async def boom(*args, **kwargs):
        raise RuntimeError("injected")

    monkeypatch.setattr(job_ingest_db, "_apply_absence", boom)  # after presence rewrote job 1
    report = await (await harness.sink()).accept(
        discovered(ref), scan([job("1", "Changed")], observed_at=at(3), ref=ref)
    )

    assert report.status is ApplyStatus.PERSIST_FAILED
    assert await harness.counts(ref) == before  # no extra scan row either
    assert await harness.titles(ref) == {"1": "Baseline", "2": "Other"}


async def test_a_real_database_error_rolls_back_the_whole_board(harness):
    """Not injected: a NUL byte is a genuine Postgres error, raised by the
    job insert after the board, scan and link rows were already written."""
    ref = harness.ref()
    poisoned = NormalizedJob(
        external_id="1", title="a\x00b", source_url="https://x.com/1", content_hash="h"
    )

    report = await (await harness.sink()).accept(
        discovered(ref), scan([job("2"), poisoned], observed_at=T0, ref=ref)
    )

    assert (report.status, report.error_code) == (
        ApplyStatus.PERSIST_FAILED,
        PersistErrorCode.DATABASE_ERROR,
    )
    assert await harness.counts(ref) == EMPTY


# --- redaction ---------------------------------------------------------------------


SECRET = "ZZ-SCRAPED-DESCRIPTION-SENTINEL-ZZ"


async def test_a_database_error_never_logs_scraped_content(harness, caplog):
    ref = harness.ref()
    poisoned = NormalizedJob(
        external_id="1",
        title="a\x00b",
        source_url="https://x.com/1",
        content_hash="h",
        description_text=SECRET * 100,
    )
    with caplog.at_level(logging.DEBUG):
        await (await harness.sink()).accept(
            discovered(ref),
            scan([job("2", description_text=SECRET), poisoned], observed_at=T0, ref=ref),
        )

    records = [r for r in caplog.records if r.name.startswith("app.")]
    assert records, "the failure must still be logged"
    for record in records:
        assert record.exc_info is None  # no traceback: it carries the SQL parameters
        rendered = f"{record.getMessage()} {getattr(record, 'extra_fields', '')}"
        assert SECRET not in rendered and "INSERT" not in rendered
    (failure,) = [r for r in records if r.getMessage() == "job_ingest.persist_failed"]
    assert failure.extra_fields["error_code"] == "database_error"
    assert failure.extra_fields["error_class"] == "DBAPIError"
    assert failure.extra_fields["sqlstate"] == "22021"  # character_not_in_repertoire
    assert SECRET not in caplog.text


def test_sqlalchemy_does_not_log_statements_or_parameters_at_the_configured_level(monkeypatch):
    """configure_logging() sets the root logger to INFO; SQLAlchemy's engine
    logger must stay quiet at that level or every statement and its bound
    parameters (job descriptions included) would be logged."""
    from app.core import logging as app_logging

    saved = logging.getLogger().handlers, logging.getLogger().level
    try:
        monkeypatch.setattr(app_logging.settings, "log_level", "INFO")
        app_logging.configure_logging()
        assert not logging.getLogger("sqlalchemy.engine").isEnabledFor(logging.INFO)
    finally:
        logging.getLogger().handlers, logging.getLogger().level = saved[0], saved[1]


# --- bounded waits --------------------------------------------------------------------


FAST = PersistencePolicy(lock_timeout=timedelta(milliseconds=300))


async def hold_board_lock(harness, ref):
    """Open a transaction that has written (and so locked) the board and
    leave it open. Returns (connection, session) for the caller to release."""
    connection = await harness.engine.connect()
    await connection.begin()
    session = AsyncSession(bind=connection, expire_on_commit=False)
    await job_ingest_db.apply_board_scan(
        session,
        research_run_id=None,
        domain="durability.test",
        board=discovered(ref),
        scan=scan([job("1")], observed_at=T0, ref=ref),
    )
    return connection, session


async def test_a_lock_wait_times_out_as_a_controlled_failure_then_retries_cleanly(harness):
    ref = harness.ref()
    connection, session = await hold_board_lock(harness, ref)
    sink = await harness.sink(persistence=FAST)
    retry_scan = scan([job("1"), job("2")], observed_at=at(2), ref=ref)

    try:
        started = time.perf_counter()
        # The ceiling turns "the timeout stopped working" into a failure here
        # instead of a CI run that waits on the holder forever.
        blocked = await asyncio.wait_for(sink.accept(discovered(ref), retry_scan), timeout=10)
        waited = time.perf_counter() - started
    finally:
        await session.commit()  # the holder finishes normally and releases the lock
        await connection.commit()
        await connection.close()

    assert (blocked.status, blocked.error_code) == (
        ApplyStatus.PERSIST_FAILED,
        PersistErrorCode.LOCK_TIMEOUT,
    )
    assert 0.2 < waited < 3  # it waited the configured time, not forever
    assert (await harness.counts(ref))["scans"] == 1  # only the holder's own scan exists

    # Nothing of the timed-out attempt was written, so the same delivery
    # (same run, same board) is simply applied now - exactly once.
    retried = await sink.accept(discovered(ref), retry_scan)
    again = await sink.accept(discovered(ref), retry_scan)
    assert (retried.status, again.status) == (ApplyStatus.APPLIED, ApplyStatus.ALREADY_APPLIED)
    assert await harness.counts(ref) == {"boards": 1, "scans": 2, "postings": 2, "links": 1}


async def test_a_statement_timeout_is_a_controlled_failure_that_writes_nothing(
    harness, monkeypatch
):
    ref = harness.ref()
    sink = await harness.sink(
        persistence=PersistencePolicy(statement_timeout=timedelta(milliseconds=200))
    )

    async def wedged(db, *args, **kwargs):
        await db.execute(text("SELECT pg_sleep(5)"))

    monkeypatch.setattr(job_ingest_db, "_stamp_checked", wedged)  # runs after rows were written
    started = time.perf_counter()
    report = await sink.accept(discovered(ref), scan([job("1")], observed_at=T0, ref=ref))

    assert time.perf_counter() - started < 3
    assert (report.status, report.error_code) == (
        ApplyStatus.PERSIST_FAILED,
        PersistErrorCode.STATEMENT_TIMEOUT,
    )
    assert await harness.counts(ref) == EMPTY


async def test_the_timeouts_apply_inside_the_transaction_and_do_not_leak(harness, monkeypatch):
    ref = harness.ref()
    seen: list[tuple[str, str]] = []

    async def probe(db, *args, **kwargs):
        row = (
            await db.execute(
                text("SELECT current_setting('lock_timeout'), current_setting('statement_timeout')")
            )
        ).one()
        seen.append((row[0], row[1]))

    monkeypatch.setattr(job_ingest_db, "_stamp_checked", probe)
    sink = await harness.sink(
        persistence=PersistencePolicy(
            lock_timeout=timedelta(seconds=7), statement_timeout=timedelta(seconds=11)
        )
    )
    await sink.accept(discovered(ref), scan([job("1")], observed_at=T0, ref=ref))
    assert seen == [("7s", "11s")]

    # SET LOCAL semantics: the pooled connection is back to the server default.
    async with harness.engine.connect() as connection:
        after = (
            await connection.execute(
                text("SELECT current_setting('lock_timeout'), current_setting('statement_timeout')")
            )
        ).one()
    assert tuple(after) == ("0", "0")


def test_the_default_persistence_policy_is_bounded_and_documented():
    from app.domain.job_board import DEFAULT_PERSISTENCE_POLICY

    assert (
        timedelta(0)
        < DEFAULT_PERSISTENCE_POLICY.lock_timeout
        < DEFAULT_PERSISTENCE_POLICY.statement_timeout
    )
    assert DEFAULT_PERSISTENCE_POLICY.statement_timeout <= timedelta(minutes=1)
    assert "lock_timeout" in (PersistencePolicy.__doc__ or "")


async def test_a_waiter_that_arrives_after_the_holder_commits_just_proceeds(harness):
    """The timeout is a ceiling, not a delay: no lock contention, no wait."""
    ref = harness.ref()
    sink = await harness.sink()
    started = time.perf_counter()
    report = await sink.accept(discovered(ref), scan([job("1")], observed_at=T0, ref=ref))
    assert report.status is ApplyStatus.APPLIED and time.perf_counter() - started < 2
    await asyncio.sleep(0)  # keep the event loop honest about leftover tasks


# --- timeouts never outlive their transaction, even on a one-connection pool ----------


SETTINGS_SQL = "SELECT current_setting('lock_timeout'), current_setting('statement_timeout')"
TIGHT = PersistencePolicy(
    lock_timeout=timedelta(milliseconds=300), statement_timeout=timedelta(seconds=11)
)


@pytest.fixture
async def single_connection_pool(test_database_url):
    """Every checkout is the same backend connection, so a setting that leaked
    out of one transaction would be seen by the next user, deterministically."""
    engine = create_async_engine(test_database_url, pool_size=1, max_overflow=0)
    try:
        yield engine
    finally:
        await engine.dispose()


async def backend_state(engine) -> tuple[int, tuple[str, str]]:
    async with engine.connect() as connection:
        pid = await connection.scalar(text("SELECT pg_backend_pid()"))
        settings = tuple((await connection.execute(text(SETTINGS_SQL))).one())
    return pid, settings


async def pooled_sink(harness, engine, policy=TIGHT) -> PersistingJobScanSink:
    return PersistingJobScanSink(
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        claim=await harness.claim(),
        persistence=policy,
    )


async def test_timeouts_do_not_leak_after_a_successful_transaction(harness, single_connection_pool):
    ref = harness.ref()
    before_pid, _ = await backend_state(single_connection_pool)

    sink = await pooled_sink(harness, single_connection_pool)
    report = await sink.accept(discovered(ref), scan([job("1")], observed_at=T0, ref=ref))
    assert report.status is ApplyStatus.APPLIED

    after_pid, settings = await backend_state(single_connection_pool)
    assert after_pid == before_pid  # the pool really did hand back the same connection
    assert settings == ("0", "0")


async def test_timeouts_do_not_leak_after_an_injected_failure(
    harness, single_connection_pool, monkeypatch
):
    ref = harness.ref()
    during: list[tuple[str, str]] = []

    async def probe_then_fail(db, *args, **kwargs):
        row = (await db.execute(text(SETTINGS_SQL))).one()
        during.append(tuple(row))
        raise RuntimeError("injected")

    monkeypatch.setattr(job_ingest_db, "_stamp_checked", probe_then_fail)
    sink = await pooled_sink(harness, single_connection_pool)
    report = await sink.accept(discovered(ref), scan([job("1")], observed_at=T0, ref=ref))

    assert report.status is ApplyStatus.PERSIST_FAILED
    assert during == [("300ms", "11s")]  # the policy was in force inside the transaction...
    _, settings = await backend_state(single_connection_pool)
    assert settings == ("0", "0")  # ...and the rollback took it away
    assert await harness.counts(ref) == EMPTY


async def test_timeouts_do_not_leak_after_a_lock_timeout(harness, single_connection_pool):
    ref = harness.ref()
    connection, session = await hold_board_lock(harness, ref)
    sink = await pooled_sink(harness, single_connection_pool)
    try:
        blocked = await asyncio.wait_for(
            sink.accept(discovered(ref), scan([job("1")], observed_at=at(2), ref=ref)), timeout=10
        )
    finally:
        await session.commit()
        await connection.commit()
        await connection.close()

    assert blocked.error_code is PersistErrorCode.LOCK_TIMEOUT
    # The transaction that timed out was aborted by Postgres; the connection
    # that goes back to the pool must be clean, not carrying its settings.
    _, settings = await backend_state(single_connection_pool)
    assert settings == ("0", "0")
