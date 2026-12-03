"""Research-run claims and fencing: atomic claims with an attempt token,
lease renewal by heartbeat, fenced completion/failure/ingestion, recovery of
expired leases bounded by MAX_ATTEMPTS, and job behaviour on deadline,
cancellation and claim loss. Leases are expired by moving
`claim_expires_at` back in the database, never by sleeping."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db import research_run as research_run_db
from app.db.research_run import ResearchRunClaim, ResearchRunClaimLostError
from app.domain.extraction import assign_source_document_id
from app.domain.job_board import ApplyStatus
from app.domain.research_outcomes import CLAIM_TTL, MAX_ATTEMPTS, ResearchRunErrorCode
from app.domain.website_discovery import PageType
from app.jobs import research_company as job
from app.jobs.job_scan_sink import PersistingJobScanSink
from app.jobs.worker import WorkerSettings
from app.models.research_run import ResearchRun
from app.models.source_document import SourceDocument
from app.services.company_research import CompanyResearchResult, CompanyResearchService
from tests.test_extraction_service import _doc
from tests.test_research_company_job import (
    _fake_research_result,
    _patch_llm_provider,
    _patch_session_factory,
)

pytestmark = pytest.mark.asyncio


async def _new_run(db: AsyncSession, request_id: str, caller: str = "inroad-api") -> uuid.UUID:
    run, _ = await research_run_db.create_or_get_existing(
        db, caller_service=caller, request_id=request_id, domain="stripe.com"
    )
    return run.id


async def _claim(db: AsyncSession, run_id: uuid.UUID) -> ResearchRunClaim | None:
    return await research_run_db.claim_run(
        db, run_id=run_id, ttl=CLAIM_TTL, max_attempts=MAX_ATTEMPTS
    )


async def _expire(db: AsyncSession, run_id: uuid.UUID) -> None:
    await db.execute(
        update(ResearchRun)
        .where(ResearchRun.id == run_id)
        .values(claim_expires_at=func.clock_timestamp() - timedelta(seconds=1))
    )
    await db.commit()


async def _fetch(db: AsyncSession, run_id: uuid.UUID) -> ResearchRun:
    run = await db.scalar(
        select(ResearchRun)
        .where(ResearchRun.id == run_id)
        .execution_options(populate_existing=True)
    )
    assert run is not None
    return run


async def _complete(db: AsyncSession, claim: ResearchRunClaim) -> None:
    await research_run_db.complete_run(
        db,
        claim=claim,
        discovery_result=None,
        crawl_summary=None,
        extraction_summary=None,
        jobs_summary=None,
    )


class FakeRedis:
    """arq's enqueue semantics that matter here: a second job with the same
    `_job_id` is refused (None) while the first exists."""

    def __init__(self) -> None:
        self.jobs: dict[str, tuple[str, tuple[Any, ...]]] = {}

    async def enqueue_job(self, name: str, *args: Any, _job_id: str | None = None) -> Any:
        key = _job_id or uuid.uuid4().hex
        if key in self.jobs:
            return None
        self.jobs[key] = (name, args)
        return object()


# --- claims ------------------------------------------------------------------------------


async def test_a_claim_takes_a_pending_run_with_a_fresh_attempt_and_lease(db_session):
    run_id = await _new_run(db_session, "claim-basic")

    claim = await _claim(db_session, run_id)

    assert claim is not None and claim.attempt == 1 and claim.domain == "stripe.com"
    run = await _fetch(db_session, run_id)
    assert run.status == "running" and run.started_at is not None
    remaining = await db_session.scalar(
        select(ResearchRun.claim_expires_at - func.clock_timestamp()).where(
            ResearchRun.id == run_id
        )
    )
    assert timedelta(seconds=100) < remaining <= CLAIM_TTL


async def test_a_live_claim_cannot_be_taken(db_session):
    run_id = await _new_run(db_session, "claim-live")
    assert await _claim(db_session, run_id) is not None

    assert await _claim(db_session, run_id) is None


async def test_an_expired_claim_is_taken_over_and_the_old_holder_is_fenced_out(db_session):
    run_id = await _new_run(db_session, "claim-takeover")
    old = await _claim(db_session, run_id)
    await _expire(db_session, run_id)

    new = await _claim(db_session, run_id)

    assert new is not None and new.attempt == old.attempt + 1
    with pytest.raises(ResearchRunClaimLostError):
        await research_run_db.renew_claim(db_session, claim=old, ttl=CLAIM_TTL)
    with pytest.raises(ResearchRunClaimLostError):
        await _complete(db_session, old)
    assert (
        await research_run_db.fail_run(
            db_session, claim=old, code=ResearchRunErrorCode.UNEXPECTED_ERROR
        )
        is False
    )
    assert await research_run_db.lock_claim(db_session, claim=old) is False
    await db_session.rollback()

    await _complete(db_session, new)
    assert (await _fetch(db_session, run_id)).status == "completed"


async def test_an_expired_claim_writes_nothing_even_before_anyone_takes_over(db_session):
    """Expiry alone ends the holder's right to write, not only a takeover."""
    run_id = await _new_run(db_session, "claim-expired-untaken")
    claim = await _claim(db_session, run_id)
    await _expire(db_session, run_id)

    with pytest.raises(ResearchRunClaimLostError):
        await research_run_db.renew_claim(db_session, claim=claim, ttl=CLAIM_TTL)
    with pytest.raises(ResearchRunClaimLostError):
        await _complete(db_session, claim)
    assert (await _fetch(db_session, run_id)).status == "running"


async def test_renewal_extends_a_held_lease(db_session):
    run_id = await _new_run(db_session, "claim-renew")
    claim = await _claim(db_session, run_id)
    await db_session.execute(
        update(ResearchRun)
        .where(ResearchRun.id == run_id)
        .values(claim_expires_at=func.clock_timestamp() + timedelta(seconds=5))
    )
    await db_session.commit()

    await research_run_db.renew_claim(db_session, claim=claim, ttl=CLAIM_TTL)

    remaining = await db_session.scalar(
        select(ResearchRun.claim_expires_at - func.clock_timestamp()).where(
            ResearchRun.id == run_id
        )
    )
    assert remaining > timedelta(seconds=100)


async def test_claims_stop_at_max_attempts(db_session):
    run_id = await _new_run(db_session, "claim-exhausted")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        claim = await _claim(db_session, run_id)
        assert claim is not None and claim.attempt == attempt
        await _expire(db_session, run_id)

    assert await _claim(db_session, run_id) is None


@pytest.mark.parametrize("terminal", ["completed", "failed"])
async def test_a_finished_run_is_never_claimed_again(db_session, terminal):
    run_id = await _new_run(db_session, f"claim-{terminal}")
    claim = await _claim(db_session, run_id)
    if terminal == "completed":
        await _complete(db_session, claim)
    else:
        await research_run_db.fail_run(
            db_session, claim=claim, code=ResearchRunErrorCode.DEADLINE_EXCEEDED
        )

    assert await _claim(db_session, run_id) is None
    assert (await _fetch(db_session, run_id)).status == terminal


async def test_a_running_run_without_a_lease_is_refused_by_the_database(db_session):
    """What a worker from before the claim migration would write."""
    run_id = await _new_run(db_session, "claim-old-worker")
    with pytest.raises(IntegrityError):
        await db_session.execute(
            update(ResearchRun).where(ResearchRun.id == run_id).values(status="running")
        )
        await db_session.flush()
    await db_session.rollback()


async def test_a_failure_keeps_an_earlier_attempts_jobs_summary(db_session):
    run_id = await _new_run(db_session, "claim-jobs-summary")
    first = await _claim(db_session, run_id)
    await research_run_db.fail_run(
        db_session,
        claim=first,
        code=ResearchRunErrorCode.DEADLINE_EXCEEDED,
        jobs_summary={"status": "completed", "boards": []},
    )
    await research_run_db.reset_for_retry(
        db_session,
        caller_service="inroad-api",
        run_id=run_id,
        retryable={ResearchRunErrorCode.DEADLINE_EXCEEDED},
        max_attempts=MAX_ATTEMPTS,
    )
    second = await _claim(db_session, run_id)

    await research_run_db.fail_run(
        db_session, claim=second, code=ResearchRunErrorCode.DEADLINE_EXCEEDED, jobs_summary=None
    )

    assert (await _fetch(db_session, run_id)).jobs_summary == {"status": "completed", "boards": []}


# --- real concurrency: separate connections, committed rows ------------------------------


@dataclass
class Live:
    """A real engine on the test database; rows it commits carry `tag`."""

    engine: Any
    tag: str


@pytest.fixture
async def live(test_database_url):
    live = Live(create_async_engine(test_database_url, pool_size=12, max_overflow=0), "")
    live.tag = f"conc-{uuid.uuid4().hex[:10]}"
    try:
        yield live
    finally:
        async with AsyncSession(live.engine) as cleanup:
            await cleanup.execute(
                delete(ResearchRun).where(ResearchRun.request_id.like(f"{live.tag}%"))
            )
            await cleanup.commit()
        await live.engine.dispose()


async def _committed_run(live: Live, suffix: str) -> uuid.UUID:
    async with AsyncSession(live.engine, expire_on_commit=False) as db:
        return await _new_run(db, f"{live.tag}-{suffix}")


async def test_concurrent_claims_on_one_run_have_exactly_one_winner(live):
    run_id = await _committed_run(live, "claim")

    async def claim_once():
        async with AsyncSession(live.engine, expire_on_commit=False) as db:
            return await _claim(db, run_id)

    claims = await asyncio.gather(*(claim_once() for _ in range(10)))

    winners = [c for c in claims if c is not None]
    assert len(winners) == 1 and winners[0].attempt == 1


async def test_concurrent_takeovers_of_an_expired_claim_have_exactly_one_winner(live):
    run_id = await _committed_run(live, "takeover")
    async with AsyncSession(live.engine, expire_on_commit=False) as db:
        await _claim(db, run_id)
        await _expire(db, run_id)

    async def claim_once():
        async with AsyncSession(live.engine, expire_on_commit=False) as db:
            return await _claim(db, run_id)

    claims = await asyncio.gather(*(claim_once() for _ in range(10)))

    winners = [c for c in claims if c is not None]
    assert len(winners) == 1 and winners[0].attempt == 2


async def test_a_takeover_waits_for_an_open_ingestion_transaction(live):
    """lock_claim(share=True), which every sink transaction takes first,
    blocks the row update a takeover needs until that transaction ends."""
    run_id = await _committed_run(live, "share-lock")
    async with AsyncSession(live.engine, expire_on_commit=False) as db:
        claim = await _claim(db, run_id)

    async with AsyncSession(live.engine) as sink_tx:
        assert await research_run_db.lock_claim(sink_tx, claim=claim, share=True)
        async with AsyncSession(live.engine) as other:
            await other.execute(text("SET LOCAL lock_timeout = '300ms'"))
            with pytest.raises(Exception) as blocked:
                await other.execute(
                    update(ResearchRun)
                    .where(ResearchRun.id == run_id)
                    .values(claim_expires_at=func.clock_timestamp())
                )
            assert (
                "lock" in type(blocked.value).__name__.lower()
                or "lock" in str(blocked.value).lower()
            )
        await sink_tx.commit()


async def test_concurrent_sweeps_abandon_each_exhausted_run_once(live):
    ids = []
    for i in range(6):
        run_id = await _committed_run(live, f"abandon-{i}")
        async with AsyncSession(live.engine, expire_on_commit=False) as db:
            for _ in range(MAX_ATTEMPTS):
                await _claim(db, run_id)
                await _expire(db, run_id)
        ids.append(run_id)

    async def sweep():
        async with AsyncSession(live.engine, expire_on_commit=False) as db:
            return await research_run_db.abandon_exhausted_runs(
                db, max_attempts=MAX_ATTEMPTS, limit=100
            )

    results = await asyncio.gather(*(sweep() for _ in range(4)))

    closed = [run_id for result in results for run_id in result if run_id in ids]
    assert sorted(closed) == sorted(ids)


# --- the sink ----------------------------------------------------------------------------


async def test_the_sink_writes_nothing_for_a_lost_claim(db_session):
    run_id = await _new_run(db_session, "sink-lost")
    old = await _claim(db_session, run_id)
    await _expire(db_session, run_id)
    await _claim(db_session, run_id)
    applied: list[Any] = []

    async def must_not_run(*args, **kwargs):
        applied.append(args)

    sink = PersistingJobScanSink(session_factory=lambda: _same(db_session), claim=old)
    from app.db import job_ingest as job_ingest_db

    original = job_ingest_db.apply_board_scan
    job_ingest_db.apply_board_scan = must_not_run  # type: ignore[assignment]
    try:
        report = await sink.accept(board=_FakeBoard(), scan=object())  # type: ignore[arg-type]
    finally:
        job_ingest_db.apply_board_scan = original  # type: ignore[assignment]

    assert report.status is ApplyStatus.CLAIM_LOST
    assert report.error_code is None
    assert applied == []


class _FakeBoard:
    class ref:  # noqa: N801 - mimics DiscoveredBoard.ref
        class provider:  # noqa: N801
            value = "greenhouse"


class _same:  # noqa: N801 - an async context manager over an existing session
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def __aenter__(self) -> AsyncSession:
        return self.session

    async def __aexit__(self, *exc: Any) -> None:
        return None


# --- the job -----------------------------------------------------------------------------


@pytest.fixture
def real_sessions(live, monkeypatch):
    """Separate sessions per call, as in production: the heartbeat and the
    job never share one, so cancelling a renewal cannot disturb a write."""
    monkeypatch.setattr(
        job, "async_session_factory", async_sessionmaker(live.engine, expire_on_commit=False)
    )
    _patch_llm_provider(monkeypatch)
    return live


async def _live_fetch(live: Live, run_id: uuid.UUID) -> ResearchRun:
    async with AsyncSession(live.engine, expire_on_commit=False) as db:
        return await _fetch(db, run_id)


@pytest.fixture
def fast_heartbeat(monkeypatch):
    monkeypatch.setattr(job, "HEARTBEAT_INTERVAL", timedelta(milliseconds=20))
    monkeypatch.setattr(job, "CLAIM_TTL", timedelta(seconds=30))


async def test_the_heartbeat_renews_while_research_runs(real_sessions, monkeypatch, fast_heartbeat):
    run_id = await _committed_run(real_sessions, "job-heartbeat")
    renewals = 0
    real_renew = research_run_db.renew_claim

    async def counting_renew(db, *, claim, ttl):
        nonlocal renewals
        renewals += 1
        await real_renew(db, claim=claim, ttl=ttl)

    monkeypatch.setattr(research_run_db, "renew_claim", counting_renew)

    async def slow(self, domain: str, *, skip_extractors=frozenset()) -> CompanyResearchResult:
        await asyncio.sleep(0.25)
        return _fake_research_result(domain)

    monkeypatch.setattr(CompanyResearchService, "run", slow)

    await job.research_company({}, str(run_id))

    assert renewals >= 3
    assert (await _live_fetch(real_sessions, run_id)).status == "completed"


async def test_a_lost_claim_cancels_research_and_writes_nothing(
    real_sessions, monkeypatch, fast_heartbeat
):
    run_id = await _committed_run(real_sessions, "job-claim-lost")
    cancelled = asyncio.Event()

    async def lost(db, *, claim, ttl):
        raise ResearchRunClaimLostError

    monkeypatch.setattr(research_run_db, "renew_claim", lost)

    async def long_research(
        self, domain: str, *, skip_extractors=frozenset()
    ) -> CompanyResearchResult:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return _fake_research_result(domain)

    monkeypatch.setattr(CompanyResearchService, "run", long_research)

    await asyncio.wait_for(job.research_company({}, str(run_id)), timeout=5)

    assert cancelled.is_set()
    run = await _live_fetch(real_sessions, run_id)
    assert run.status == "running" and run.error_code is None and run.discovery_result is None


async def test_failing_renewals_stop_research_before_the_lease_could_lapse(
    real_sessions, monkeypatch
):
    monkeypatch.setattr(job, "HEARTBEAT_INTERVAL", timedelta(milliseconds=20))
    monkeypatch.setattr(job, "CLAIM_TTL", timedelta(milliseconds=70))
    run_id = await _committed_run(real_sessions, "job-renew-errors")

    async def unreachable_db(db, *, claim, ttl):
        raise ConnectionError("database unreachable")

    monkeypatch.setattr(research_run_db, "renew_claim", unreachable_db)

    async def long_research(
        self, domain: str, *, skip_extractors=frozenset()
    ) -> CompanyResearchResult:
        await asyncio.sleep(30)
        return _fake_research_result(domain)

    monkeypatch.setattr(CompanyResearchService, "run", long_research)

    await asyncio.wait_for(job.research_company({}, str(run_id)), timeout=5)

    assert (await _live_fetch(real_sessions, run_id)).discovery_result is None


async def test_a_cancelled_job_writes_nothing_and_recovery_re_offers_the_run(
    db_session, monkeypatch
):
    _patch_session_factory(monkeypatch, db_session)
    _patch_llm_provider(monkeypatch)
    run_id = await _new_run(db_session, "job-cancelled")
    started = asyncio.Event()

    async def hang(self, domain: str, *, skip_extractors=frozenset()) -> CompanyResearchResult:
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    monkeypatch.setattr(CompanyResearchService, "run", hang)
    task = asyncio.create_task(job.research_company({}, str(run_id)))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    run = await _fetch(db_session, run_id)
    assert run.status == "running" and run.error_code is None

    await _expire(db_session, run_id)
    redis = FakeRedis()
    await job.recover_research_runs({"redis": redis})
    assert list(redis.jobs) == [f"research:{run_id}:1"]
    assert redis.jobs[f"research:{run_id}:1"] == ("research_company", (str(run_id),))


async def test_a_job_past_its_deadline_fails_the_run(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    _patch_llm_provider(monkeypatch)
    monkeypatch.setattr(job, "RESEARCH_DEADLINE_SECONDS", 0.05)
    run_id = await _new_run(db_session, "job-deadline")

    async def slow(self, domain: str, *, skip_extractors=frozenset()) -> CompanyResearchResult:
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    monkeypatch.setattr(CompanyResearchService, "run", slow)

    with pytest.raises(TimeoutError):
        await job.research_company({}, str(run_id))

    run = await _fetch(db_session, run_id)
    assert (run.status, run.error_code) == ("failed", "deadline_exceeded")
    assert run.claim_expires_at is None


async def test_a_timeout_inside_research_is_an_unexpected_error(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    _patch_llm_provider(monkeypatch)
    run_id = await _new_run(db_session, "job-inner-timeout")

    async def inner_timeout(
        self, domain: str, *, skip_extractors=frozenset()
    ) -> CompanyResearchResult:
        raise TimeoutError

    monkeypatch.setattr(CompanyResearchService, "run", inner_timeout)

    with pytest.raises(TimeoutError):
        await job.research_company({}, str(run_id))

    assert (await _fetch(db_session, run_id)).error_code == "unexpected_error"


async def test_a_stale_worker_cannot_complete_after_a_takeover(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    _patch_llm_provider(monkeypatch)
    run_id = await _new_run(db_session, "job-stale")

    async def overtaken(self, domain: str, *, skip_extractors=frozenset()) -> CompanyResearchResult:
        # This worker stalls; its lease runs out and another worker claims.
        await _expire(db_session, run_id)
        assert await _claim(db_session, run_id) is not None
        result = _fake_research_result(domain)
        doc = _doc("https://stripe.com/about", page_type=PageType.ABOUT)
        document_id = assign_source_document_id(run_id, doc.normalized_url)
        crawl = replace(result.crawl, documents=[doc])
        extraction = replace(result.extraction, document_ids={doc.normalized_url: document_id})
        return replace(result, crawl=crawl, extraction=extraction)

    monkeypatch.setattr(CompanyResearchService, "run", overtaken)

    await job.research_company({}, str(run_id))

    run = await _fetch(db_session, run_id)
    assert (run.status, run.attempt) == ("running", 2)
    assert run.discovery_result is None
    documents = await db_session.scalar(
        select(func.count())
        .select_from(SourceDocument)
        .where(SourceDocument.research_run_id == run_id)
    )
    assert documents == 0


async def test_a_stale_worker_cannot_fail_a_newer_attempt(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    _patch_llm_provider(monkeypatch)
    run_id = await _new_run(db_session, "job-stale-failure")

    async def overtaken_then_crash(
        self, domain: str, *, skip_extractors=frozenset()
    ) -> CompanyResearchResult:
        await _expire(db_session, run_id)
        assert await _claim(db_session, run_id) is not None
        raise ValueError("old worker crashes after losing the run")

    monkeypatch.setattr(CompanyResearchService, "run", overtaken_then_crash)

    with pytest.raises(ValueError):
        await job.research_company({}, str(run_id))

    run = await _fetch(db_session, run_id)
    assert (run.status, run.attempt, run.error_code) == ("running", 2, None)


async def test_redelivery_of_an_old_job_does_not_disturb_the_live_attempt(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    run_id = await _new_run(db_session, "job-redelivered")
    claim = await _claim(db_session, run_id)

    async def unreachable(
        self, domain: str, *, skip_extractors=frozenset()
    ) -> CompanyResearchResult:
        raise AssertionError("a held run must not be researched twice")

    monkeypatch.setattr(CompanyResearchService, "run", unreachable)

    await job.research_company({}, str(run_id))

    run = await _fetch(db_session, run_id)
    assert (run.status, run.attempt) == ("running", claim.attempt)


# --- recovery ----------------------------------------------------------------------------


async def _age_created(db: AsyncSession, run_id: uuid.UUID, by: timedelta) -> None:
    await db.execute(
        update(ResearchRun)
        .where(ResearchRun.id == run_id)
        .values(created_at=func.clock_timestamp() - by)
    )
    await db.commit()


async def test_recovery_re_offers_expired_runs_once_per_attempt(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    run_id = await _new_run(db_session, "rec-reoffer")
    await _claim(db_session, run_id)
    await _expire(db_session, run_id)
    redis = FakeRedis()

    await job.recover_research_runs({"redis": redis})
    await job.recover_research_runs({"redis": redis})  # a second sweeper, same tick

    assert list(redis.jobs) == [f"research:{run_id}:1"]
    assert (await _fetch(db_session, run_id)).status == "running"  # the next claim takes it


async def test_recovery_abandons_a_run_out_of_attempts(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    run_id = await _new_run(db_session, "rec-exhausted")
    for _ in range(MAX_ATTEMPTS):
        await _claim(db_session, run_id)
        await _expire(db_session, run_id)
    redis = FakeRedis()

    await job.recover_research_runs({"redis": redis})

    run = await _fetch(db_session, run_id)
    assert (run.status, run.error_code, run.attempt) == ("failed", "abandoned", MAX_ATTEMPTS)
    assert redis.jobs == {}


async def test_recovery_fails_pending_runs_whose_job_was_lost(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    lost = await _new_run(db_session, "rec-lost")
    await _age_created(db_session, lost, job.PENDING_ABANDONED_AFTER + timedelta(minutes=1))
    fresh = await _new_run(db_session, "rec-fresh")

    await job.recover_research_runs({"redis": FakeRedis()})

    assert (await _fetch(db_session, lost)).error_code == "dispatch_lost"
    assert (await _fetch(db_session, fresh)).status == "pending"


async def test_recovery_leaves_live_and_finished_runs_alone(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    live = await _new_run(db_session, "rec-live")
    await _claim(db_session, live)
    done = await _new_run(db_session, "rec-done")
    await _complete(db_session, await _claim(db_session, done))
    await _age_created(db_session, done, timedelta(days=2))
    redis = FakeRedis()

    await job.recover_research_runs({"redis": redis})

    assert (await _fetch(db_session, live)).status == "running"
    assert (await _fetch(db_session, done)).status == "completed"
    assert redis.jobs == {}


async def test_recovery_never_creates_runs(db_session, monkeypatch):
    _patch_session_factory(monkeypatch, db_session)
    run_id = await _new_run(db_session, "rec-no-create")
    await _claim(db_session, run_id)
    await _expire(db_session, run_id)
    before = await db_session.scalar(select(func.count()).select_from(ResearchRun))

    await job.recover_research_runs({"redis": FakeRedis()})

    assert await db_session.scalar(select(func.count()).select_from(ResearchRun)) == before


# --- configuration -------------------------------------------------------------------------


async def test_worker_timeouts_and_leases_nest():
    research = next(
        f for f in WorkerSettings.functions if getattr(f, "name", None) == "research_company"
    )
    assert research.timeout_s == job.JOB_TIMEOUT_SECONDS
    assert research.max_tries == job.JOB_MAX_TRIES
    assert job.RESEARCH_DEADLINE_SECONDS < job.JOB_TIMEOUT_SECONDS
    assert job.HEARTBEAT_INTERVAL * 3 < job.CLAIM_TTL
    from app.domain.extraction import DEFAULT_EXTRACTION_POLICY
    from app.domain.website_crawl import DEFAULT_CRAWL_POLICY
    from app.domain.website_discovery import DEFAULT_POLICY

    stages = (
        DEFAULT_POLICY.overall_timeout_seconds
        + DEFAULT_CRAWL_POLICY.overall_timeout_seconds
        + DEFAULT_EXTRACTION_POLICY.overall_extraction_deadline_seconds
    )
    assert stages < job.RESEARCH_DEADLINE_SECONDS


async def test_the_recovery_sweep_is_scheduled():
    assert "cron:recover_research_runs" in {cron.name for cron in WorkerSettings.cron_jobs}


async def test_no_worker_consumes_the_smoke_queue():
    assert WorkerSettings.queue_name != "arq:sourcing-smoke"
