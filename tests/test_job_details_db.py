"""Per-job detail reads and description retention against a real Postgres:
what a scan that did not read a job's detail keeps, the described-ids
lookup, and the retention sweep (including the content_hash reset that lets
a reappearing posting get its description back)."""

from __future__ import annotations

import contextlib
import dataclasses
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import settings
from app.db import job_ingest as job_ingest_db
from app.db import job_reads, job_retention
from app.domain.job_board import (
    BoardDiscoverySource,
    BoardRef,
    EmploymentType,
    JobProvider,
    ScanOutcome,
)
from app.jobs import job_description_retention
from app.jobs.described_jobs import DbDescribedJobs
from app.models.job_board import JobBoard
from app.models.job_posting import JobPosting
from tests.ats_helpers import discovered, job, scan

WD = BoardRef(JobProvider.WORKDAY, "acme/AcmeCareers", "wd5")
DOMAIN = "acme-details.com"
NOW = datetime.now(UTC).replace(microsecond=0)
POSTED = datetime(2026, 11, 4, tzinfo=UTC)


async def apply(db: AsyncSession, board_scan, ref: BoardRef = WD):
    return await job_ingest_db.apply_board_scan(
        db,
        research_run_id=None,
        domain=DOMAIN,
        board=discovered(ref, BoardDiscoverySource.CAREERS_PAGE_LINK, None),
        scan=board_scan,
    )


async def stored(db: AsyncSession, external_id: str, ref: BoardRef = WD) -> JobPosting:
    return await db.scalar(
        select(JobPosting)
        .join(JobBoard, JobBoard.id == JobPosting.board_id)
        .where(
            JobBoard.provider == ref.provider.value,
            JobBoard.board_token == ref.token,
            JobPosting.external_id == external_id,
        )
        .execution_options(populate_existing=True)
    )


def detailed(external_id: str, **overrides):
    """A job as a detail read produces it."""
    fields = {
        "description_text": "Build the Python platform.",
        "posted_at": POSTED,
        "employment_type": EmploymentType.FULL_TIME,
        "country": "US",
        "content_hash": f"detail-{external_id}",
    }
    fields.update(overrides)
    return job(external_id, **fields)


def listing_only(external_id: str, **overrides):
    """The same job from the listing alone: detail not read this scan."""
    fields = {"content_hash": f"listing-{external_id}", "detail_skipped": True}
    fields.update(overrides)
    return job(external_id, **fields)


def at(days_ago: float) -> datetime:
    return NOW - timedelta(days=days_ago)


def wd_scan(jobs, observed_at):
    return scan(jobs, observed_at=observed_at, outcome=ScanOutcome.INCOMPLETE, ref=WD)


# --- what a scan without the detail keeps ------------------------------------


async def test_listing_only_scan_keeps_every_detail_field_it_did_not_read(db_session):
    await apply(db_session, wd_scan([detailed("JR1")], at(2)))
    await apply(db_session, wd_scan([listing_only("JR1", title="Renamed")], at(1)))

    row = await stored(db_session, "JR1")
    assert row.title == "Renamed"  # listing fields still update
    assert row.description_text == "Build the Python platform."
    assert row.posted_at == POSTED
    assert row.employment_type == "full_time"
    assert row.country == "US"
    assert row.last_seen_at == at(1)


async def test_a_value_the_listing_does_supply_still_wins(db_session):
    await apply(db_session, wd_scan([detailed("JR1")], at(2)))
    await apply(db_session, wd_scan([listing_only("JR1", country="GB")], at(1)))
    row = await stored(db_session, "JR1")
    assert row.country == "GB"
    assert row.description_text == "Build the Python platform."


async def test_a_new_detail_read_replaces_the_stored_values(db_session):
    await apply(db_session, wd_scan([detailed("JR1")], at(3)))
    await apply(db_session, wd_scan([listing_only("JR1")], at(2)))
    await apply(
        db_session,
        wd_scan([detailed("JR1", description_text="New text.", content_hash="v2")], at(1)),
    )
    assert (await stored(db_session, "JR1")).description_text == "New text."


async def test_a_detail_read_that_found_no_description_clears_it(db_session):
    """detail_skipped is the only thing that preserves: a read that came
    back without a description is a real removal, as for other providers."""
    await apply(db_session, wd_scan([detailed("JR1")], at(2)))
    await apply(
        db_session,
        wd_scan([detailed("JR1", description_text=None, content_hash="v2")], at(1)),
    )
    assert (await stored(db_session, "JR1")).description_text is None


async def test_an_older_listing_only_scan_cannot_clobber_a_newer_detail(db_session):
    await apply(db_session, wd_scan([detailed("JR1")], at(1)))
    await apply(db_session, wd_scan([listing_only("JR1", country="GB")], at(2)))
    row = await stored(db_session, "JR1")
    assert row.country == "US" and row.description_text == "Build the Python platform."


async def test_first_sight_without_a_detail_stores_the_listing(db_session):
    await apply(db_session, wd_scan([listing_only("JR9", country="US")], at(1)))
    row = await stored(db_session, "JR9")
    assert row.description_text is None and row.country == "US"


# --- which jobs are already described ---------------------------------------


async def test_described_ids_are_per_board_and_only_with_text(db_session):
    other = BoardRef(JobProvider.WORKDAY, "acme/Other", "wd5")
    await apply(db_session, wd_scan([detailed("JR1"), listing_only("JR2")], at(1)))
    await apply(db_session, scan([detailed("JR3")], observed_at=at(1), ref=other), ref=other)

    ids = await job_reads.described_external_ids(
        db_session, provider="workday", region="wd5", board_token_key=WD.key
    )
    assert ids == frozenset({"JR1"})
    unknown = await job_reads.described_external_ids(
        db_session, provider="workday", region="wd1", board_token_key=WD.key
    )
    assert unknown == frozenset()


def session_factory_for(db: AsyncSession):
    @contextlib.asynccontextmanager
    async def factory():
        yield db

    return factory


async def test_db_described_jobs_answers_through_its_own_session(db_session):
    await apply(db_session, wd_scan([detailed("JR1")], at(1)))
    lookup = DbDescribedJobs(session_factory_for(db_session))
    assert await lookup.described(WD) == frozenset({"JR1"})


async def test_db_described_jobs_never_raises():
    @contextlib.asynccontextmanager
    async def broken():
        raise RuntimeError("database down")
        yield  # pragma: no cover

    assert await DbDescribedJobs(broken).described(WD) == frozenset()


# --- retention ----------------------------------------------------------------


async def test_retention_clears_only_postings_unseen_past_the_window(db_session):
    await apply(db_session, wd_scan([detailed("OLD")], at(45)))
    await apply(db_session, wd_scan([detailed("NEW")], at(2)))

    cleared = await job_retention.clear_stale_descriptions(
        db_session, unseen_before=at(30), limit=10_000
    )
    assert cleared >= 1
    old, new = await stored(db_session, "OLD"), await stored(db_session, "NEW")
    assert old.description_text is None
    assert old.content_hash == job_retention.CLEARED_HASH
    assert old.title and old.source_url and old.first_seen_at  # the row stays
    assert new.description_text == "Build the Python platform."


@pytest.mark.parametrize("plan", ["any", "nested loop"])
async def test_retention_respects_its_batch_limit(db_session, plan):
    if plan == "nested loop":
        # The plan that ran the batch again for each row and cleared all five.
        for other in ("hashagg", "hashjoin", "mergejoin", "material", "sort"):
            await db_session.execute(text(f"SET LOCAL enable_{other} = off"))
    await apply(db_session, wd_scan([detailed(f"B{i}") for i in range(5)], at(60)))
    # Leave only ours to clear, so the limit is what stops it.
    await db_session.execute(
        update(JobPosting)
        .where(JobPosting.external_id.not_in([f"B{i}" for i in range(5)]))
        .values(description_text=None)
    )
    assert (
        await job_retention.clear_stale_descriptions(db_session, unseen_before=at(30), limit=2) == 2
    )


async def test_a_cleared_posting_that_reappears_unchanged_gets_its_text_back(db_session):
    """The upsert only rewrites content when content_hash differs; retention
    resets the hash so an unchanged posting still compares as changed."""
    ref = BoardRef(JobProvider.GREENHOUSE, "acme-retention")
    same = job("1", description_text="Original text.", content_hash="h1")
    await apply(db_session, scan([same], observed_at=at(45), ref=ref), ref=ref)
    await job_retention.clear_stale_descriptions(db_session, unseen_before=at(30), limit=10_000)
    assert (await stored(db_session, "1", ref)).description_text is None

    await apply(db_session, scan([same], observed_at=at(0), ref=ref), ref=ref)
    assert (await stored(db_session, "1", ref)).description_text == "Original text."


async def test_retention_job_does_nothing_while_disabled(monkeypatch, db_session):
    await apply(db_session, wd_scan([detailed("OLD")], at(45)))
    monkeypatch.setattr(settings, "job_description_retention_enabled", False)
    monkeypatch.setattr(
        job_description_retention, "async_session_factory", session_factory_for(db_session)
    )
    await job_description_retention.clear_stale_job_descriptions({})
    assert (await stored(db_session, "OLD")).description_text is not None


async def test_retention_job_clears_in_batches_when_enabled(monkeypatch, db_session):
    await apply(db_session, wd_scan([detailed(f"OLD{i}") for i in range(5)], at(45)))
    monkeypatch.setattr(settings, "job_description_retention_enabled", True)
    monkeypatch.setattr(settings, "job_description_retention_days", 30)
    monkeypatch.setattr(job_description_retention, "BATCH_SIZE", 2)
    monkeypatch.setattr(
        job_description_retention, "async_session_factory", session_factory_for(db_session)
    )
    await job_description_retention.clear_stale_job_descriptions({})
    for i in range(5):
        assert (await stored(db_session, f"OLD{i}")).description_text is None


def test_retention_runs_one_at_a_time_and_is_registered():
    from app.jobs.worker import WorkerSettings

    cron = job_description_retention.cron_job()
    assert cron.unique and cron.job_id == job_description_retention.JOB_ID
    assert any(
        getattr(c.coroutine, "scheduled_original", c.coroutine)
        is job_description_retention.clear_stale_job_descriptions
        for c in WorkerSettings.cron_jobs
    )


def test_retention_is_off_by_default():
    from app.core.settings import Settings

    assert Settings.model_fields["job_description_retention_enabled"].default is False
    assert Settings.model_fields["job_description_retention_days"].default == 30


def test_detail_columns_are_real_columns():
    from app.domain.job_board import DETAIL_COLUMNS

    assert set(DETAIL_COLUMNS) <= set(JobPosting.__table__.columns.keys())
    assert dataclasses.fields(job("x"))  # sanity: NormalizedJob builds
