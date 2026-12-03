"""app/db/job_ingest.py against a real Postgres: lifecycle transitions,
stale-scan safety, idempotency, domain associations, token identity and
database invariants. Every apply takes an explicit observed_at, so
out-of-order commits are simulated by simply applying scans in a different
order than their timestamps."""

from __future__ import annotations

import itertools
import json
import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ats import normalize
from app.ats.base import ScanContext
from app.ats.greenhouse import GreenhouseAdapter
from app.db import job_ingest as job_ingest_db
from app.db import research_run as research_run_db
from app.domain.budget import JobBoardBudget
from app.domain.job_board import (
    ApplyStatus,
    BoardDiscoverySource,
    BoardRef,
    JobBoardPolicy,
    JobProvider,
    ScanOutcome,
    ScanReason,
)
from app.models.domain_job_board import DomainJobBoard
from app.models.job_board import JobBoard
from app.models.job_board_scan import JobBoardScan
from app.models.job_posting import JobPosting
from app.net.fetcher import SafeFetcher
from tests.ats_helpers import (
    ACME_GREENHOUSE,
    ACME_LEVER,
    T0,
    VERIFIED,
    at,
    discovered,
    greenhouse_job,
    greenhouse_payload,
    job,
    json_response,
    scan,
    transport_for,
)

DOMAIN = "acme.com"


async def apply(
    db: AsyncSession,
    board_scan,
    *,
    ref: BoardRef = ACME_GREENHOUSE,
    run_id=None,
    domain: str = DOMAIN,
    source: BoardDiscoverySource = BoardDiscoverySource.CAREERS_PAGE_LINK,
    url: str | None = "https://acme.com/careers",
):
    return await job_ingest_db.apply_board_scan(
        db,
        research_run_id=run_id,
        domain=domain,
        board=discovered(ref, source, url),
        scan=board_scan,
    )


async def new_run(db: AsyncSession, name: str):
    run, _ = await research_run_db.create_or_get_existing(
        db, caller_service="inroad-api", request_id=name, domain=DOMAIN
    )
    return run.id


async def posting(db: AsyncSession, external_id: str, ref: BoardRef = ACME_GREENHOUSE):
    return await db.scalar(
        select(JobPosting)
        .join(JobBoard, JobBoard.id == JobPosting.board_id)
        .where(JobBoard.board_token == ref.token, JobPosting.external_id == external_id)
        .execution_options(populate_existing=True)
    )


async def board(db: AsyncSession, ref: BoardRef = ACME_GREENHOUSE):
    return await db.scalar(
        select(JobBoard)
        .where(JobBoard.board_token == ref.token, JobBoard.provider == ref.provider.value)
        .execution_options(populate_existing=True)
    )


async def count(db: AsyncSession, model) -> int:
    return await db.scalar(select(func.count()).select_from(model))


def absent(observed_at: datetime, **kwargs):
    """A COMPLETE scan that lists nothing (so every open job is absent)."""
    return scan([], observed_at=observed_at, **kwargs)


# --- basic lifecycle ------------------------------------------------------


async def test_first_scan_creates_board_jobs_scan_and_association(db_session):
    report = await apply(db_session, scan([job("1"), job("2")], observed_at=T0))

    assert report.status is ApplyStatus.APPLIED and report.jobs_upserted == 2
    one = await posting(db_session, "1")
    assert (one.status, one.first_seen_at, one.last_seen_at, one.last_checked_at) == (
        "open",
        T0,
        T0,
        T0,
    )
    assert (one.missed_scans, one.missed_since, one.closed_at) == (0, None, None)
    assert await count(db_session, JobBoardScan) == 1
    link = await db_session.scalar(select(DomainJobBoard))
    assert (link.domain, link.discovery_source) == (DOMAIN, "careers_page_link")


@pytest.mark.parametrize("provider", list(JobProvider))
async def test_every_provider_board_can_be_stored(db_session, provider):
    # job_boards_provider_check must list every JobProvider, or that
    # provider's scans fail persist_failed on every run.
    ref = BoardRef(provider=provider, token="acme")
    report = await apply(db_session, scan([job("1")], observed_at=T0), ref=ref)

    assert report.status is ApplyStatus.APPLIED
    assert (await board(db_session, ref)).provider == provider.value


async def test_scan_stats_are_recorded_including_skipped_descriptions(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    stats = (await db_session.scalar(select(JobBoardScan))).stats
    assert stats["descriptions_skipped"] == 0
    assert {"requests_made", "entries_seen", "jobs_normalized", "dropped_malformed"} <= stats.keys()


async def test_job_closes_only_after_two_spaced_complete_absences(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))

    first = await apply(db_session, absent(at(2)))
    assert first.absence_counted and first.jobs_closed == 0
    mid = await posting(db_session, "1")
    assert (mid.status, mid.missed_scans, mid.missed_since) == ("open", 1, at(2))

    second = await apply(db_session, absent(at(4)))
    assert second.jobs_closed == 1
    closed = await posting(db_session, "1")
    assert (closed.status, closed.closed_at, closed.missed_scans) == ("closed", at(4), 2)
    assert closed.last_seen_at == T0  # last time it was actually seen


async def test_a_closed_job_reopens_when_seen_again_and_keeps_first_seen(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, absent(at(2)))
    await apply(db_session, absent(at(4)))

    await apply(db_session, scan([job("1", "Engineer v2")], observed_at=at(6)))
    reopened = await posting(db_session, "1")
    assert (reopened.status, reopened.closed_at, reopened.missed_scans, reopened.missed_since) == (
        "open",
        None,
        0,
        None,
    )
    assert (reopened.first_seen_at, reopened.last_seen_at, reopened.title) == (
        T0,
        at(6),
        "Engineer v2",
    )


async def test_presence_between_absences_resets_the_streak(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, absent(at(2)))
    await apply(db_session, scan([job("1")], observed_at=at(4)))
    await apply(db_session, absent(at(6)))
    one = await posting(db_session, "1")
    assert (one.status, one.missed_scans, one.missed_since) == ("open", 1, at(6))


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        (ScanOutcome.INCOMPLETE, ScanReason.PAGE_LIMIT_REACHED),
        (ScanOutcome.INCOMPLETE, ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR),
        (ScanOutcome.FAILED, ScanReason.PROVIDER_UNAVAILABLE),
        (ScanOutcome.FAILED, ScanReason.RATE_LIMITED),
    ],
)
async def test_incomplete_and_failed_scans_never_count_absence(db_session, outcome, reason):
    await apply(db_session, scan([job("1")], observed_at=T0))
    for hours in (2, 4, 6, 8):
        report = await apply(db_session, absent(at(hours), outcome=outcome, reason=reason))
        assert report.absence_counted is False and report.jobs_closed == 0
    one = await posting(db_session, "1")
    assert (one.status, one.missed_scans, one.last_seen_at) == ("open", 0, T0)


async def test_incomplete_scan_still_upserts_and_refreshes_jobs_it_saw(db_session):
    incomplete = dict(outcome=ScanOutcome.INCOMPLETE, reason=ScanReason.PAGE_LIMIT_REACHED)
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, scan([job("1", "Renamed"), job("2")], observed_at=at(2), **incomplete))

    assert (await posting(db_session, "1")).title == "Renamed"
    two = await posting(db_session, "2")
    assert (two.status, two.last_seen_at, two.last_checked_at) == ("open", at(2), None)


async def test_identified_but_unparsed_entries_are_not_treated_as_absent(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    for hours in (2, 4, 6):
        # The entry was in the listing (so seen) but failed normalization.
        await apply(db_session, scan([], seen={"1"}, observed_at=at(hours)))
    one = await posting(db_session, "1")
    assert (one.status, one.missed_scans, one.last_seen_at) == ("open", 0, at(6))


async def test_scans_closer_than_the_spacing_do_not_count_absence(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    counted = await apply(db_session, absent(at(2)))
    too_soon = await apply(db_session, absent(at(2, minutes=30)))
    later = await apply(db_session, absent(at(3, minutes=10)))

    assert (counted.absence_counted, too_soon.absence_counted, later.absence_counted) == (
        True,
        False,
        True,
    )
    one = await posting(db_session, "1")
    assert (one.status, one.closed_at) == ("closed", at(3, minutes=10))


async def test_exactly_one_hour_apart_counts(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, absent(at(1)))
    report = await apply(db_session, absent(at(2)))
    assert report.absence_counted and report.jobs_closed == 1


async def test_complete_scan_stamps_last_checked_on_open_jobs_only_forward(db_session):
    await apply(db_session, scan([job("1"), job("2")], observed_at=T0))
    await apply(db_session, scan([job("1")], observed_at=at(3)))
    assert (await posting(db_session, "1")).last_checked_at == at(3)
    assert (await posting(db_session, "2")).last_checked_at == at(3)  # absent but checked
    await apply(db_session, scan([job("1")], observed_at=at(1)))  # older: never moves back
    assert (await posting(db_session, "1")).last_checked_at == at(3)


async def test_large_listing_is_chunked_under_the_bind_parameter_limit(db_session):
    jobs = [job(str(i)) for i in range(1200)]
    report = await apply(db_session, scan(jobs, observed_at=T0))
    assert report.jobs_upserted == 1200
    assert await count(db_session, JobPosting) == 1200


# --- stale-scan safety ------------------------------------------------------


async def test_T1_older_absence_committing_late_cannot_count_against_a_newer_presence(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, scan([job("1")], observed_at=at(5)))  # B: newest, lists it
    late = await apply(db_session, absent(at(3)))  # A: older, lacks it, commits last

    assert late.absence_counted is False
    one = await posting(db_session, "1")
    assert (one.status, one.missed_scans, one.last_seen_at) == ("open", 0, at(5))


async def test_T2_presence_inside_an_absence_streak_reopens_a_closed_job(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, absent(at(2)))  # missed_since = 2h
    await apply(db_session, absent(at(4)))  # closed at 4h
    assert (await posting(db_session, "1")).status == "closed"

    # A scan observed at 3h (between the two absences) commits late.
    await apply(db_session, scan([job("1")], observed_at=at(3)))
    one = await posting(db_session, "1")
    assert (one.status, one.closed_at, one.missed_scans, one.missed_since) == (
        "open",
        None,
        0,
        None,
    )
    assert one.last_seen_at == at(3)


async def test_T3_presence_from_before_the_streak_does_not_reopen(db_session):
    await apply(db_session, scan([job("1")], observed_at=at(1)))
    await apply(db_session, absent(at(2)))
    await apply(db_session, absent(at(4)))
    assert (await posting(db_session, "1")).status == "closed"

    await apply(db_session, scan([job("1")], observed_at=T0))  # older than the streak start
    one = await posting(db_session, "1")
    assert (one.status, one.closed_at, one.missed_scans) == ("closed", at(4), 2)
    assert one.first_seen_at == T0  # but it genuinely was seen then
    assert one.last_seen_at == at(1)


async def test_T4_spacing_gives_the_same_result_in_either_commit_order(db_session):
    """10:00 counted, 10:20 too close, 11:05 counted - whether 11:05 or
    10:20 commits first."""

    async def final(order) -> tuple:
        await db_session.execute(text("TRUNCATE sourcing.job_boards CASCADE"))
        await apply(db_session, scan([job("1")], observed_at=T0))
        scans = {
            "a": absent(at(1)),
            "b": absent(at(1, minutes=20)),
            "c": absent(at(2, minutes=5)),
        }
        for key in order:
            await apply(db_session, scans[key])
        one = await posting(db_session, "1")
        return one.status, one.missed_scans

    assert await final("abc") == ("closed", 2)
    assert await final("acb") == ("closed", 2)  # c counted, then b is stale
    assert await final("cab") == ("open", 1)  # c first makes a and b stale: safe direction


async def test_equal_timestamps_presence_wins(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, scan([job("1")], observed_at=at(2)))
    report = await apply(db_session, absent(at(2)))  # same instant as a presence
    assert report.jobs_closed == 0
    assert (await posting(db_session, "1")).missed_scans == 0


async def test_content_follows_the_newest_scan_in_every_commit_order(db_session):
    versions = {"v1": at(0), "v2": at(1), "v3": at(2)}
    for order in itertools.permutations(versions):
        await db_session.execute(text("TRUNCATE sourcing.job_boards CASCADE"))
        for title in order:
            await apply(db_session, scan([job("1", title)], observed_at=versions[title]))
        one = await posting(db_session, "1")
        assert (one.title, one.last_seen_at, one.first_seen_at) == ("v3", at(2), at(0)), order


async def test_out_of_order_commits_never_close_more_than_in_order_application(db_session):
    """Safety property over every commit order of the same three scans:
    a job is closed only when the scans are applied in observed order."""
    scans = [scan([job("1")], observed_at=T0), absent(at(2)), absent(at(4))]
    for permutation in itertools.permutations(range(3)):
        await db_session.execute(text("TRUNCATE sourcing.job_boards CASCADE"))
        for index in permutation:
            await apply(db_session, scans[index])
        one = await posting(db_session, "1")
        assert (one.first_seen_at, one.last_seen_at) == (T0, T0), permutation
        assert (one.status == "closed") == (permutation == (0, 1, 2)), permutation


async def test_stale_scan_does_not_move_the_absence_watermark_backwards(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, absent(at(6)))
    await apply(db_session, absent(at(3)))  # stale
    assert (await board(db_session)).last_absence_evaluated_at == at(6)


async def test_future_clock_skew_is_clamped_to_the_database_clock(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    future = datetime(2099, 1, 1, tzinfo=UTC)
    await apply(db_session, absent(future))

    db_now = await db_session.scalar(select(func.clock_timestamp()))
    row = await board(db_session)
    assert row.last_absence_evaluated_at <= db_now + timedelta(seconds=1)
    assert row.last_checked_at <= db_now + timedelta(seconds=1)
    scan_row = await db_session.scalar(select(JobBoardScan))
    assert scan_row.observed_at <= db_now + timedelta(seconds=1)


# --- idempotency ------------------------------------------------------------


async def test_reapplying_the_same_run_and_board_is_a_noop(db_session):
    run_id = await new_run(db_session, "idem")
    await apply(db_session, scan([job("1")], observed_at=T0), run_id=run_id)
    await apply(db_session, absent(at(2)), run_id=run_id)
    snapshot = (await posting(db_session, "1")).missed_scans

    repeat = await apply(db_session, absent(at(2)), run_id=run_id)
    assert repeat.status is ApplyStatus.ALREADY_APPLIED
    assert (await posting(db_session, "1")).missed_scans == snapshot
    assert await count(db_session, JobBoardScan) == 1  # the second apply was a no-op


async def test_two_runs_scanning_within_the_spacing_do_not_double_count(db_session):
    first, second = await new_run(db_session, "r1"), await new_run(db_session, "r2")
    await apply(db_session, scan([job("1")], observed_at=T0), run_id=first)
    await apply(db_session, absent(at(2)), run_id=first)
    await apply(db_session, absent(at(2, minutes=1)), run_id=second)
    assert (await posting(db_session, "1")).missed_scans == 1


# --- failed / not-found scans -----------------------------------------------


async def test_board_not_found_persists_nothing(db_session):
    failed = scan([], observed_at=T0, outcome=ScanOutcome.FAILED, reason=ScanReason.BOARD_NOT_FOUND)
    report = await apply(db_session, failed)
    assert report.status is ApplyStatus.NOT_RECORDED
    assert [await count(db_session, m) for m in (JobBoard, JobBoardScan, DomainJobBoard)] == [
        0,
        0,
        0,
    ]


async def test_other_failures_keep_the_association_and_leave_jobs_untouched(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    failed = scan(
        [], observed_at=at(2), outcome=ScanOutcome.FAILED, reason=ScanReason.PROVIDER_UNAVAILABLE
    )
    report = await apply(db_session, failed)

    assert report.status is ApplyStatus.APPLIED and report.jobs_upserted == 0
    assert (await posting(db_session, "1")).last_seen_at == T0
    assert (await board(db_session)).last_checked_at == at(2)
    assert (await board(db_session)).last_complete_scan_at == T0
    scan_row = await db_session.scalar(select(JobBoardScan).where(JobBoardScan.outcome == "failed"))
    assert scan_row.reason == "provider_unavailable"


# --- domain associations ----------------------------------------------------


async def test_association_upsert_keeps_strongest_source_and_widest_time_range(db_session):
    site, careers = BoardDiscoverySource.SITE_LINK, BoardDiscoverySource.CAREERS_PAGE_LINK
    run_a, run_b, run_c = [await new_run(db_session, n) for n in ("a", "b", "c")]

    await apply(
        db_session,
        scan([job("1")], observed_at=at(2)),
        run_id=run_a,
        source=site,
        url="https://acme.com/blog",
    )
    await apply(
        db_session,
        scan([job("1")], observed_at=at(4)),
        run_id=run_b,
        source=careers,
        url="https://acme.com/careers",
    )
    await apply(
        db_session,
        scan([job("1")], observed_at=at(6)),
        run_id=run_c,
        source=site,
        url="https://acme.com/other",
    )
    # A run that committed late with an older observation:
    await apply(
        db_session,
        scan([job("1")], observed_at=T0),
        run_id=await new_run(db_session, "d"),
        source=site,
    )

    link = await db_session.scalar(select(DomainJobBoard))
    assert link.discovery_source == "careers_page_link"
    assert link.discovered_from_url == "https://acme.com/careers"
    assert link.first_discovered_at == T0
    assert link.last_discovered_at == at(6)
    assert link.last_discovery_run_id == run_c
    assert await count(db_session, DomainJobBoard) == 1


async def test_a_domain_can_have_many_boards_and_a_board_many_domains(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0), ref=ACME_GREENHOUSE)
    await apply(db_session, scan([job("2")], observed_at=T0, ref=ACME_LEVER), ref=ACME_LEVER)
    await apply(
        db_session, scan([job("1")], observed_at=at(1)), domain="acme.io"
    )  # new domain, same board

    links = (
        await db_session.execute(select(DomainJobBoard.domain, JobBoard.provider).join(JobBoard))
    ).all()
    assert sorted((d, p) for d, p in links) == [
        ("acme.com", "greenhouse"),
        ("acme.com", "lever"),
        ("acme.io", "greenhouse"),
    ]
    assert await count(db_session, JobBoard) == 2  # the domain change duplicated nothing
    assert await count(db_session, JobPosting) == 2


async def test_partial_rediscovery_keeps_missing_boards_and_their_jobs_untouched(db_session):
    run_one, run_two = await new_run(db_session, "one"), await new_run(db_session, "two")
    await apply(db_session, scan([job("g1")], observed_at=T0), ref=ACME_GREENHOUSE, run_id=run_one)
    await apply(
        db_session,
        scan([job("l1")], observed_at=T0, ref=ACME_LEVER),
        ref=ACME_LEVER,
        run_id=run_one,
    )

    # Run two's crawl was cut short and only rediscovered the Greenhouse board.
    await apply(db_session, absent(at(3)), ref=ACME_GREENHOUSE, run_id=run_two)
    await apply(
        db_session, absent(at(6)), ref=ACME_GREENHOUSE, run_id=await new_run(db_session, "three")
    )

    lever_link = await db_session.scalar(
        select(DomainJobBoard).join(JobBoard).where(JobBoard.provider == "lever")
    )
    assert lever_link is not None and lever_link.last_discovered_at == T0
    lever_job = await posting(db_session, "l1", ACME_LEVER)
    assert (lever_job.status, lever_job.missed_scans, lever_job.last_seen_at) == ("open", 0, T0)
    assert (
        await posting(db_session, "g1")
    ).status == "closed"  # the scanned board still progressed


# --- identity ----------------------------------------------------------------


async def test_token_case_is_preserved_and_different_cases_are_different_boards(db_session):
    upper, lower = (
        BoardRef(JobProvider.GREENHOUSE, "Acme"),
        BoardRef(JobProvider.GREENHOUSE, "acme"),
    )
    await apply(db_session, scan([job("1")], observed_at=T0, ref=upper), ref=upper)
    await apply(db_session, scan([job("1")], observed_at=T0, ref=lower), ref=lower)

    tokens = (
        await db_session.execute(select(JobBoard.board_token, JobBoard.board_token_key))
    ).all()
    assert sorted(tokens) == [("Acme", "Acme"), ("acme", "acme")]
    assert await count(db_session, JobPosting) == 2


async def test_same_token_on_different_providers_or_regions_is_a_different_board(db_session):
    refs = [
        BoardRef(JobProvider.GREENHOUSE, "acme"),
        BoardRef(JobProvider.LEVER, "acme"),
        BoardRef(JobProvider.LEVER, "acme", "eu"),
    ]
    for ref in refs:
        await apply(db_session, scan([job("1")], observed_at=T0, ref=ref), ref=ref)
    assert await count(db_session, JobBoard) == 3


# --- database invariants --------------------------------------------------------


async def test_database_rejects_inconsistent_closed_state(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    for statement in (
        "UPDATE sourcing.job_postings SET status = 'closed'",  # closed without closed_at
        "UPDATE sourcing.job_postings SET closed_at = now()",  # closed_at while open
        "UPDATE sourcing.job_postings SET status = 'weird'",
        "UPDATE sourcing.job_postings SET missed_scans = -1",
    ):
        with pytest.raises(IntegrityError):
            async with db_session.begin_nested():
                await db_session.execute(text(statement))


async def test_job_history_survives_run_deletion(db_session):
    run_id = await new_run(db_session, "doomed")
    await apply(db_session, scan([job("1")], observed_at=T0), run_id=run_id)
    await db_session.execute(
        text("DELETE FROM sourcing.research_runs WHERE id = :id"), {"id": run_id}
    )

    assert await count(db_session, JobPosting) == 1
    scan_row = await db_session.scalar(select(JobBoardScan))
    assert scan_row.research_run_id is None


async def test_deleting_a_board_cascades_to_its_data(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    await db_session.execute(text("DELETE FROM sourcing.job_boards"))
    assert [await count(db_session, m) for m in (JobPosting, JobBoardScan, DomainJobBoard)] == [
        0,
        0,
        0,
    ]


# --- review follow-ups: lifecycle guards that had no direct test -----------------


async def test_closure_needs_two_valid_absences_after_the_latest_sighting(db_session):
    """The sighting arrives through an INCOMPLETE scan, which does not move
    the absence watermark - so an older COMPLETE absence that commits late is
    still 'counted' board-wide. For this job it must be ignored, and closure
    must wait for two absences that are both after the 5h sighting."""
    incomplete = {"outcome": ScanOutcome.INCOMPLETE, "reason": ScanReason.PAGE_LIMIT_REACHED}
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, scan([job("1")], observed_at=at(5), **incomplete))

    late = await apply(db_session, absent(at(3)))  # older than the sighting
    assert late.absence_counted is True  # the board's watermark advances...
    one = await posting(db_session, "1")
    assert (one.status, one.missed_scans, one.missed_since) == (
        "open",
        0,
        None,
    )  # ...the job's streak does not

    await apply(db_session, absent(at(7)))  # first absence after the sighting
    one = await posting(db_session, "1")
    assert (one.status, one.missed_scans, one.missed_since) == ("open", 1, at(7))

    final = await apply(db_session, absent(at(9)))  # second one
    one = await posting(db_session, "1")
    assert final.jobs_closed == 1
    assert (one.status, one.missed_scans, one.closed_at, one.last_seen_at) == (
        "closed",
        2,
        at(9),
        at(5),
    )


async def test_a_closed_job_is_frozen_under_later_absence_scans(db_session):
    await apply(db_session, scan([job("1")], observed_at=T0))
    await apply(db_session, absent(at(2)))
    await apply(db_session, absent(at(4)))

    def frozen(row):
        return (
            row.status,
            row.closed_at,
            row.missed_scans,
            row.missed_since,
            row.last_seen_at,
            row.first_seen_at,
        )

    closed = frozen(await posting(db_session, "1"))
    assert closed[:3] == ("closed", at(4), 2)

    other_job_present = scan([job("2")], observed_at=at(8))
    incomplete_absence = absent(
        at(10), outcome=ScanOutcome.INCOMPLETE, reason=ScanReason.PAGE_LIMIT_REACHED
    )
    for later in (absent(at(6)), other_job_present, absent(at(8, minutes=30)), incomplete_absence):
        report = await apply(db_session, later)
        assert report.jobs_closed == 0  # nothing newly closed
        assert frozen(await posting(db_session, "1")) == closed


async def test_a_failed_scan_carrying_jobs_cannot_insert_or_overwrite_postings(db_session):
    """BoardScan.failed() builds empty scans, but BoardScan is a plain
    dataclass: apply_board_scan must not trust a FAILED scan's payload."""
    await apply(db_session, scan([job("1", "Original")], observed_at=T0))
    before = await posting(db_session, "1")
    snapshot = (before.title, before.content_hash, before.last_seen_at, before.last_checked_at)

    poisoned = scan(
        [job("1", "HIJACKED"), job("2", "Injected")],
        observed_at=at(3),
        outcome=ScanOutcome.FAILED,
        reason=ScanReason.PROVIDER_UNAVAILABLE,
        seen={"1", "2", "3"},
    )
    report = await apply(db_session, poisoned)

    assert report.status is ApplyStatus.APPLIED and report.absence_counted is False
    assert report.jobs_upserted == 0  # nothing was written, so nothing is reported as written
    after = await posting(db_session, "1")
    assert (after.title, after.content_hash, after.last_seen_at, after.last_checked_at) == snapshot
    assert await posting(db_session, "2") is None
    assert await count(db_session, JobPosting) == 1
    assert (await board(db_session)).last_checked_at == at(3)  # the attempt is still recorded
    failed_scan = await db_session.scalar(
        select(JobBoardScan).where(JobBoardScan.outcome == "failed")
    )
    assert failed_scan is not None and failed_scan.reason == "provider_unavailable"


# --- content_hash gating -------------------------------------------------------------


async def test_unchanged_content_hash_keeps_stored_content_but_still_updates_presence(db_session):
    await apply(db_session, scan([job("1", "Stored title", content_hash="h1")], observed_at=T0))
    await apply(db_session, absent(at(2)))  # opens an absence streak
    assert (await posting(db_session, "1")).missed_scans == 1

    # Same hash, different surface value: content must not be rewritten...
    await apply(
        db_session, scan([job("1", "Would overwrite", content_hash="h1")], observed_at=at(4))
    )

    one = await posting(db_session, "1")
    assert one.title == "Stored title"
    # ...but presence and timestamps still move, and the streak resets.
    assert (one.last_seen_at, one.last_checked_at, one.missed_scans, one.missed_since) == (
        at(4),
        at(4),
        0,
        None,
    )


async def test_changed_content_hash_rewrites_content(db_session):
    await apply(db_session, scan([job("1", "Old", content_hash="h1")], observed_at=T0))
    await apply(db_session, scan([job("1", "New", content_hash="h2")], observed_at=at(2)))
    one = await posting(db_session, "1")
    assert (one.title, one.content_hash) == ("New", "h2")


async def test_an_unchanged_job_reopens_without_rewriting_content(db_session):
    await apply(db_session, scan([job("1", "Stored", content_hash="h1")], observed_at=T0))
    await apply(db_session, absent(at(2)))
    await apply(db_session, absent(at(4)))
    assert (await posting(db_session, "1")).status == "closed"

    await apply(db_session, scan([job("1", "Ignored", content_hash="h1")], observed_at=at(6)))
    one = await posting(db_session, "1")
    assert (one.status, one.closed_at, one.title) == ("open", None, "Stored")


async def _toast_bytes(db: AsyncSession) -> int:
    return await db.scalar(
        text(
            "SELECT pg_relation_size(reltoastrelid) FROM pg_class "
            "WHERE oid = 'sourcing.job_postings'::regclass"
        )
    )


async def test_rescanning_an_unchanged_job_does_not_rewrite_its_large_text(db_session):
    """The point of the gate, measured: if every rescan re-stored the 40 KB
    description, the TOAST relation would grow by about that much per scan."""
    rnd = random.Random(1)
    description = "".join(rnd.choice("0123456789abcdef") for _ in range(40_000))
    big = job("1", content_hash="same", description_text=description)
    await apply(db_session, scan([big], observed_at=T0))
    after_first = await _toast_bytes(db_session)
    assert after_first > 0  # the text really is out of line

    for hours in range(1, 9):
        await apply(db_session, scan([big], observed_at=at(hours)))
    assert await _toast_bytes(db_session) == after_first


# --- hostile provider values reach the database intact ----------------------------------


async def test_hostile_provider_values_normalize_and_persist(db_session):
    """One poisoned field used to fail the whole board's write: a lone
    surrogate (asyncpg cannot encode it) or a timestamp that overflows when
    converted to UTC."""
    surrogate = json.loads('"Eng\\ud800ineer \\udfff"')
    hostile = normalize.build_job(
        external_id="1",
        title=surrogate,
        source_url="https://acme.com/jobs/1",
        locations=[surrogate],
        department=surrogate,
        posted_at=normalize.parse_iso_datetime("0001-01-01T00:00:00+14:00"),
        provider_updated_at=normalize.parse_epoch_millis(10**15),
        description="<p>" + surrogate + "</p>",
    )
    fine = normalize.build_job(
        external_id="2",
        title="Fine",
        source_url="https://acme.com/jobs/2",
        posted_at=normalize.parse_iso_datetime("9999-12-31T23:59:59-14:00"),
    )
    assert hostile is not None and fine is not None

    report = await apply(db_session, scan([hostile, fine], observed_at=T0))

    assert report.status is ApplyStatus.APPLIED and report.jobs_upserted == 2
    row = await posting(db_session, "1")
    assert row.title == "Engineer"
    assert (row.posted_at, row.provider_updated_at) == (None, None)
    assert (await posting(db_session, "2")).posted_at is None


# --- the closure invariant (what the docs promise, and no more) ------------------------


def _spec_scan(spec):
    minutes, kind, present = spec
    outcome = {
        "complete": ScanOutcome.COMPLETE,
        "incomplete": ScanOutcome.INCOMPLETE,
        "failed": ScanOutcome.FAILED,
    }[kind]
    reason = None if outcome is ScanOutcome.COMPLETE else ScanReason.PAGE_LIMIT_REACHED
    when = at(minutes=minutes)
    if outcome is ScanOutcome.FAILED:
        return scan([], observed_at=when, outcome=outcome, reason=ScanReason.PROVIDER_UNAVAILABLE)
    return scan([job("1" if present else "2")], observed_at=when, outcome=outcome, reason=reason)


def _closure_is_supported(specs) -> bool:
    """The documented invariant: two COMPLETE scans lacking the job, at
    least `absence_spacing` apart, both observed after its latest sighting
    in any (non-failed) scan."""
    sightings = [m for m, kind, present in specs if kind != "failed" and present]
    absences = sorted(m for m, kind, present in specs if kind == "complete" and not present)
    last_seen = max(sightings)
    return any(
        later - earlier >= 60
        for i, earlier in enumerate(absences)
        for later in absences[i + 1 :]
        if earlier > last_seen
    )


async def _final_state(db, specs):
    await db.execute(text("TRUNCATE sourcing.job_boards CASCADE"))
    for spec in specs:
        await apply(db, _spec_scan(spec))
    return await posting(db, "1")


async def test_no_commit_order_ever_produces_an_unsupported_closure(db_session):
    rnd = random.Random(20261020)
    kinds = [("complete", True), ("complete", False), ("incomplete", True), ("incomplete", False)]
    kinds.append(("failed", False))
    closed_runs = 0
    for _ in range(60):
        minutes = sorted(rnd.sample(range(0, 720, 5), rnd.randint(3, 8)))
        specs = [(m, *rnd.choice(kinds)) for m in minutes]
        specs[0] = (minutes[0], "complete", True)  # something has to create the job
        orders = [specs] + [rnd.sample(specs, len(specs)) for _ in range(4)]
        for order in orders:
            row = await _final_state(db_session, order)
            assert (row.status == "closed") == (row.closed_at is not None)
            if row.missed_since is not None:
                assert row.last_seen_at <= row.missed_since
            if row.status == "closed":
                closed_runs += 1
                assert _closure_is_supported(specs), (specs, order)
    assert closed_runs > 0  # the generator does exercise closure


async def test_the_same_scans_can_close_a_job_under_one_commit_order_and_not_another(db_session):
    """Documents the honest limit of the invariant: which absences are
    counted is anchored to the board's last counted COMPLETE scan, so the
    outcome depends on arrival order. Both outcomes below are supported by
    the evidence; neither is an unsupported closure."""
    specs = [
        (440, "complete", True),
        (445, "incomplete", True),
        (510, "complete", True),
        (550, "complete", False),
        (680, "complete", False),
    ]
    assert _closure_is_supported(specs)  # 550 and 680 are 130 min apart, both after 510

    in_order = await _final_state(db_session, specs)
    # 550 is only 40 min after the counted 510 scan, so it is presence-only.
    assert (in_order.status, in_order.missed_scans) == ("open", 1)

    late_sighting = [specs[0], specs[1], specs[3], specs[4], specs[2]]  # 510 commits last
    shuffled = await _final_state(db_session, late_sighting)
    assert (shuffled.status, shuffled.missed_scans) == ("closed", 2)


# --- skipped descriptions never erase stored ones -------------------------------------


async def description_of(db: AsyncSession, external_id: str = "1"):
    row = await posting(db, external_id)
    return row.description_text, row.title, row.content_hash


def described(external_id="1", title="Engineer", *, body="Full text", skipped=False, digest):
    return job(
        external_id,
        title,
        content_hash=digest,
        description_text=None if skipped else body,
        description_skipped=skipped,
    )


async def test_full_then_skipped_then_full_budget_keeps_the_description(db_session):
    await apply(db_session, scan([described(digest="full-1")], observed_at=T0))
    assert await description_of(db_session) == ("Full text", "Engineer", "full-1")

    # The budget ran out for this job. Its title also changed, which is a
    # legitimate update; its description is unknown, not gone.
    await apply(
        db_session,
        scan(
            [described(title="Senior Engineer", skipped=True, digest="skip-1")], observed_at=at(2)
        ),
    )
    row = await posting(db_session, "1")
    assert (row.description_text, row.title, row.last_seen_at) == (
        "Full text",
        "Senior Engineer",
        at(2),
    )

    await apply(
        db_session,
        scan([described(title="Senior Engineer", digest="full-2")], observed_at=at(4)),
    )
    assert await description_of(db_session) == ("Full text", "Senior Engineer", "full-2")


async def test_a_description_the_provider_removed_is_still_cleared(db_session):
    """Skipped (unknown) and removed (known to be gone) must stay different."""
    await apply(db_session, scan([described(digest="has")], observed_at=T0))
    await apply(
        db_session,
        scan([described(body=None, skipped=False, digest="removed")], observed_at=at(2)),
    )
    assert (await description_of(db_session))[0] is None


async def test_a_job_first_seen_with_a_skipped_description_gets_it_on_the_next_scan(db_session):
    await apply(db_session, scan([described(skipped=True, digest="skip")], observed_at=T0))
    assert (await description_of(db_session))[0] is None  # nothing to preserve yet

    await apply(db_session, scan([described(digest="full")], observed_at=at(2)))
    assert (await description_of(db_session))[0] == "Full text"


async def test_a_stale_skipped_scan_cannot_touch_content(db_session):
    await apply(db_session, scan([described(title="Newest", digest="new")], observed_at=at(5)))
    await apply(
        db_session, scan([described(title="Old", skipped=True, digest="old")], observed_at=at(1))
    )
    assert await description_of(db_session) == ("Full text", "Newest", "new")


async def test_repeated_skipped_scans_do_not_rewrite_content_once_stable(db_session):
    await apply(db_session, scan([described(digest="full")], observed_at=T0))
    await apply(
        db_session, scan([described(title="A", skipped=True, digest="skip")], observed_at=at(1))
    )
    # Same hash again: the content gate holds even for a different surface value.
    await apply(
        db_session,
        scan([described(title="IGNORED", skipped=True, digest="skip")], observed_at=at(2)),
    )
    row = await posting(db_session, "1")
    assert (row.title, row.description_text, row.last_seen_at) == ("A", "Full text", at(2))


async def test_skipped_and_read_jobs_in_one_scan_are_handled_independently(db_session):
    await apply(
        db_session,
        scan(
            [
                described("1", body="Text 1", digest="a1"),
                described("2", body="Text 2", digest="b1"),
            ],
            observed_at=T0,
        ),
    )
    await apply(
        db_session,
        scan(
            [
                described("1", skipped=True, digest="a2"),  # unknown: keep Text 1
                described("2", body="Text 2 revised", digest="b2"),  # read: replace
            ],
            observed_at=at(2),
        ),
    )
    assert (await description_of(db_session, "1"))[0] == "Text 1"
    assert (await description_of(db_session, "2"))[0] == "Text 2 revised"


async def test_a_skipped_description_still_reopens_a_closed_job_and_resets_its_streak(db_session):
    await apply(db_session, scan([described(digest="full")], observed_at=T0))
    await apply(db_session, absent(at(2)))
    await apply(db_session, absent(at(4)))
    assert (await posting(db_session, "1")).status == "closed"

    await apply(db_session, scan([described(skipped=True, digest="skip")], observed_at=at(6)))
    row = await posting(db_session, "1")
    assert (row.status, row.closed_at, row.missed_scans, row.description_text) == (
        "open",
        None,
        0,
        "Full text",
    )


async def test_budget_exhaustion_through_a_real_adapter_never_loses_stored_text(db_session):
    """End to end: the adapter really runs out of budget on the second scan."""
    html = "<p>" + "responsibilities " * 40 + "</p>"
    payload = greenhouse_payload([greenhouse_job(1, content=html), greenhouse_job(2, content=html)])

    async def scan_with(policy: JobBoardPolicy, when):
        fetcher = SafeFetcher(policy, transport=transport_for(lambda r: json_response(payload)))
        ctx = ScanContext(fetcher, JobBoardBudget(policy), policy)
        try:
            return await GreenhouseAdapter(VERIFIED).scan(ACME_GREENHOUSE, ctx, when)
        finally:
            await fetcher.aclose()

    full = await scan_with(JobBoardPolicy(), T0)
    await apply(db_session, full)
    stored = {j.external_id: j.description_text for j in full.jobs}
    assert all(stored.values())

    starved = await scan_with(JobBoardPolicy(max_html_chars_per_scan=0), at(2))
    assert starved.stats.descriptions_skipped == 2
    assert all(j.description_skipped for j in starved.jobs)
    await apply(db_session, starved)
    for external_id, expected in stored.items():
        assert (await posting(db_session, external_id)).description_text == expected

    await apply(db_session, await scan_with(JobBoardPolicy(), at(4)))
    for external_id, expected in stored.items():
        assert (await posting(db_session, external_id)).description_text == expected


async def test_incomplete_scans_report_the_jobs_they_wrote(db_session):
    report = await apply(
        db_session,
        scan(
            [job("1"), job("2")],
            observed_at=T0,
            outcome=ScanOutcome.INCOMPLETE,
            reason=ScanReason.PAGE_LIMIT_REACHED,
        ),
    )
    assert report.jobs_upserted == 2 and await count(db_session, JobPosting) == 2


async def test_the_absence_step_never_counts_a_job_the_scan_listed_whatever_ran_before_it(
    db_session,
):
    """`_apply_absence` is only reached after presence has refreshed every
    listed job, which makes its own "not in the scan's listing" filter look
    redundant. It is a second line of defence, and it must hold on its own:
    called with nothing having refreshed the listed job, it still must not
    count that job as absent."""
    from app.domain.job_board import DEFAULT_LIFECYCLE_POLICY

    await apply(db_session, scan([job("1"), job("2")], observed_at=T0))
    board_id = (await board(db_session)).id

    closed = await job_ingest_db._apply_absence(
        db_session, board_id, scan([job("1")], observed_at=at(3)), at(3), DEFAULT_LIFECYCLE_POLICY
    )

    assert closed == 0
    assert (await posting(db_session, "1")).missed_scans == 0  # listed: untouched
    assert (await posting(db_session, "2")).missed_scans == 1  # unlisted: counted
