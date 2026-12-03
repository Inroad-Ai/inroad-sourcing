"""Persistence and lifecycle rules for scanned job boards.

apply_board_scan() applies ONE finished scan of ONE board inside the
caller's transaction (the caller commits). Everything that decides whether
a job is open or closed lives here, in a few SQL statements, so the rules
are enforced by the database rather than by Python read-modify-write.

Time. Every timestamp compared below is a scan's `observed_at` - when the
scan began - never a row-write time. Scans for one board can commit in any
order (the row lock only serializes writers), so every rule is written to
be SAFE under any commit order.

The safety invariant: a job is closed only if two COMPLETE scans, observed
at least `absence_spacing` apart, both lack it and were both observed after
the job's latest sighting in any scan. Nothing else can close a job, and no
commit order can break that.

The outcome is NOT order-independent. Which absences get counted is anchored
to the board's last counted complete scan (a watermark), so the same set of
scans can close a job under one commit order and leave it open under
another. Disagreement only ever moves closure later or earlier within what
the evidence supports - never to a closure it does not support - and a scan
that arrives out of order simply counts for less.

- Presence (a job appeared in a scan observed at p):
  * content is overwritten only if p is newer than the job's last_seen_at;
  * last_seen_at only moves forward, first_seen_at only backward;
  * if p falls after the start of the job's current absence streak
    (missed_since), that streak was not consecutive: it resets and a closed
    job reopens. A presence from before the streak changes nothing.
- Absence (a job missing from a COMPLETE scan observed at s) counts only if
  s is at least `absence_spacing` after the board's absence watermark
  (last_absence_evaluated_at), and only for jobs not seen at or after s.
  A scan older than the watermark, or too close to it, is presence-only.
  Two counted absences close a job.

INCOMPLETE and FAILED scans never count absences."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, and_, case, cast, func, literal, null, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.job_board import (
    DEFAULT_LIFECYCLE_POLICY,
    DEFAULT_PERSISTENCE_POLICY,
    DETAIL_COLUMNS,
    ApplyReport,
    ApplyStatus,
    BoardDiscoverySource,
    BoardScan,
    DiscoveredBoard,
    LifecyclePolicy,
    NormalizedJob,
    PersistencePolicy,
    ScanOutcome,
    ScanReason,
)
from app.models.domain_job_board import DomainJobBoard
from app.models.job_board import JobBoard
from app.models.job_board_scan import JobBoardScan
from app.models.job_posting import JobPosting

_MAX_URL_CHARS = 2048
_INSERT_CHUNK = 500  # rows x columns must stay under asyncpg's 32767 bind limit
_CONTENT_COLUMNS = (
    "title",
    "source_url",
    "locations",
    "workplace_type",
    "department",
    "employment_type",
    "posted_at",
    "provider_updated_at",
    "description_text",
    "country",
    "content_hash",
)


async def apply_board_scan(
    db: AsyncSession,
    *,
    research_run_id: UUID | None,
    domain: str,
    board: DiscoveredBoard,
    scan: BoardScan,
    lifecycle: LifecyclePolicy = DEFAULT_LIFECYCLE_POLICY,
    persistence: PersistencePolicy = DEFAULT_PERSISTENCE_POLICY,
) -> ApplyReport:
    """Does not commit. Idempotent per (research_run_id, board): a second
    delivery of the same scan changes nothing. A database timeout (see
    PersistencePolicy) raises like any other database error, and the caller's
    rollback leaves nothing behind - so the scan is simply applied by the
    next delivery."""
    if scan.outcome is ScanOutcome.FAILED and scan.reason is ScanReason.BOARD_NOT_FOUND:
        # A token that names no board is noise, not a discovery worth keeping.
        return ApplyReport(status=ApplyStatus.NOT_RECORDED)

    await _bound_waits(db, persistence)
    observed_at = await _clamp_to_db_clock(db, scan.observed_at, lifecycle)
    board_id, watermark = await _lock_board(db, board)

    if not await _record_scan(db, board_id, research_run_id, observed_at, scan):
        return ApplyReport(status=ApplyStatus.ALREADY_APPLIED)
    await _upsert_association(db, domain, board_id, research_run_id, observed_at, board)

    complete = scan.outcome is ScanOutcome.COMPLETE
    absence_counted = complete and (
        watermark is None or observed_at >= watermark + lifecycle.absence_spacing
    )
    jobs_closed = 0
    jobs_upserted = 0

    # A FAILED scan has no usable listing: whatever it carries is ignored,
    # never written, and never counted.
    if scan.outcome is not ScanOutcome.FAILED:
        jobs_upserted = await _apply_presence(db, board_id, scan, observed_at, complete)
    if complete:
        await _stamp_checked(db, board_id, observed_at)
    if absence_counted:
        jobs_closed = await _apply_absence(db, board_id, scan, observed_at, lifecycle)

    await _update_board_clock(db, board_id, observed_at, complete, absence_counted)
    return ApplyReport(
        status=ApplyStatus.APPLIED,
        jobs_upserted=jobs_upserted,
        jobs_closed=jobs_closed,
        absence_counted=absence_counted,
    )


async def _bound_waits(db: AsyncSession, persistence: PersistencePolicy) -> None:
    """Transaction-local timeouts (set_config(..., is_local=true) is SET
    LOCAL with bind parameters): they end with this transaction, so a pooled
    connection never carries them into someone else's work."""
    for setting, value in (
        ("lock_timeout", persistence.lock_timeout),
        ("statement_timeout", persistence.statement_timeout),
    ):
        await db.execute(
            select(func.set_config(setting, f"{int(value.total_seconds() * 1000)}ms", True))
        )


async def _clamp_to_db_clock(
    db: AsyncSession, observed_at: datetime, lifecycle: LifecyclePolicy
) -> datetime:
    """A worker clock running far ahead would otherwise set a watermark in
    the future and block absence processing until real time catches up.
    clock_timestamp() (not now()) so the bound is the real current time even
    inside a long-lived transaction."""
    db_now: datetime = await db.scalar(select(func.clock_timestamp()))  # type: ignore[assignment]
    return db_now if observed_at > db_now + lifecycle.max_clock_skew else observed_at


async def _lock_board(db: AsyncSession, board: DiscoveredBoard) -> tuple[UUID, datetime | None]:
    """Get-or-create the board and take its row lock for the rest of the
    transaction, serializing concurrent scans of the same board."""
    ref = board.ref
    await db.execute(
        pg_insert(JobBoard)
        .values(
            provider=ref.provider.value,
            region=ref.region,
            board_token=ref.token,
            board_token_key=ref.key,
        )
        .on_conflict_do_nothing(constraint="job_boards_provider_region_token_key")
    )
    row = (
        await db.execute(
            select(JobBoard.id, JobBoard.last_absence_evaluated_at)
            .where(
                JobBoard.provider == ref.provider.value,
                JobBoard.region == ref.region,
                JobBoard.board_token_key == ref.key,
            )
            .with_for_update()
        )
    ).one()
    return row.id, row.last_absence_evaluated_at


async def _record_scan(
    db: AsyncSession,
    board_id: UUID,
    research_run_id: UUID | None,
    observed_at: datetime,
    scan: BoardScan,
) -> bool:
    """False if this (run, board) scan was already applied."""
    inserted = await db.scalar(
        pg_insert(JobBoardScan)
        .values(
            board_id=board_id,
            research_run_id=research_run_id,
            observed_at=observed_at,
            completed_at=scan.completed_at,
            outcome=scan.outcome.value,
            reason=scan.reason.value if scan.reason else None,
            stats=asdict(scan.stats),
        )
        .on_conflict_do_nothing(constraint="job_board_scans_research_run_id_board_id_key")
        .returning(JobBoardScan.id)
    )
    return inserted is not None


def _source_rank(column: Any) -> Any:
    return case(
        *[(column == source.value, source.rank) for source in BoardDiscoverySource], else_=0
    )


async def _upsert_association(
    db: AsyncSession,
    domain: str,
    board_id: UUID,
    research_run_id: UUID | None,
    observed_at: datetime,
    board: DiscoveredBoard,
) -> None:
    """Order-safe: whichever scan commits first, the strongest source, the
    latest discovery time and the earliest first-discovery time win."""
    table = DomainJobBoard.__table__
    stmt = pg_insert(DomainJobBoard).values(
        domain=domain,
        board_id=board_id,
        first_discovered_at=observed_at,
        last_discovered_at=observed_at,
        last_discovery_run_id=research_run_id,
        discovery_source=board.source.value,
        discovered_from_url=(board.discovered_from_url or "")[:_MAX_URL_CHARS] or None,
    )
    new = stmt.excluded
    stronger = _source_rank(new.discovery_source) > _source_rank(table.c.discovery_source)
    newer = new.last_discovered_at >= table.c.last_discovered_at
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=["domain", "board_id"],
            set_={
                "first_discovered_at": func.least(
                    table.c.first_discovered_at, new.first_discovered_at
                ),
                "last_discovered_at": func.greatest(
                    table.c.last_discovered_at, new.last_discovered_at
                ),
                "last_discovery_run_id": case(
                    (newer, new.last_discovery_run_id), else_=table.c.last_discovery_run_id
                ),
                "discovery_source": case(
                    (stronger, new.discovery_source), else_=table.c.discovery_source
                ),
                "discovered_from_url": case(
                    (stronger, new.discovered_from_url), else_=table.c.discovered_from_url
                ),
            },
        )
    )


def _presence_state(seen_at: Any) -> dict[str, Any]:
    """SET clauses applying "this job was seen at `seen_at`" to an existing
    row (all evaluated against the pre-update row)."""
    table = JobPosting.__table__
    streak_invalidated = and_(table.c.missed_since.is_not(None), seen_at > table.c.missed_since)
    no_time = cast(null(), DateTime(timezone=True))
    return {
        "last_seen_at": func.greatest(table.c.last_seen_at, seen_at),
        "first_seen_at": func.least(table.c.first_seen_at, seen_at),
        "missed_scans": case((streak_invalidated, 0), else_=table.c.missed_scans),
        "missed_since": case((streak_invalidated, no_time), else_=table.c.missed_since),
        "status": case((streak_invalidated, "open"), else_=table.c.status),
        "closed_at": case((streak_invalidated, no_time), else_=table.c.closed_at),
    }


def _job_row(
    job: NormalizedJob, board_id: UUID, observed_at: datetime, checked_at: datetime | None
) -> dict[str, Any]:
    return {
        "board_id": board_id,
        "external_id": job.external_id,
        "title": job.title,
        "source_url": job.source_url,
        "locations": list(job.locations),
        "workplace_type": job.workplace_type.value if job.workplace_type else None,
        "department": job.department,
        "employment_type": job.employment_type.value if job.employment_type else None,
        "posted_at": job.posted_at,
        "provider_updated_at": job.provider_updated_at,
        "description_text": job.description_text,
        "country": job.country,
        "content_hash": job.content_hash,
        "status": "open",
        "first_seen_at": observed_at,
        "last_seen_at": observed_at,
        "last_checked_at": checked_at,
        "missed_scans": 0,
    }


async def _apply_presence(
    db: AsyncSession, board_id: UUID, scan: BoardScan, observed_at: datetime, complete: bool
) -> int:
    """Upserts the scan's jobs and refreshes presence. Returns jobs written."""
    checked_at = observed_at if complete else None
    # Keyed by external_id: a duplicate inside one INSERT ... ON CONFLICT
    # would make Postgres refuse to touch the same row twice.
    jobs = {job.external_id: job for job in scan.jobs}

    # Jobs whose description was skipped (HTML budget) have an unknown
    # description, not an absent one, and jobs whose detail was not read
    # this scan have unknown DETAIL_COLUMNS: each kind is upserted
    # separately so the stored values are preserved.
    for preserve_description in (False, True):
        for detail_skipped in (False, True):
            group = [
                _job_row(job, board_id, observed_at, checked_at)
                for job in jobs.values()
                if job.description_skipped is preserve_description
                and job.detail_skipped is detail_skipped
            ]
            for start in range(0, len(group), _INSERT_CHUNK):
                await _upsert_jobs(
                    db,
                    group[start : start + _INSERT_CHUNK],
                    preserve_description,
                    detail_skipped=detail_skipped,
                )

    # Identified entries whose fields failed normalization are still proof
    # the job exists: refresh their presence so they are never read as absent.
    unparsed = scan.seen_external_ids - jobs.keys()
    if unparsed:
        await db.execute(
            update(JobPosting)
            .where(JobPosting.board_id == board_id, JobPosting.external_id.in_(unparsed))
            .values(**_presence_state(_at(observed_at)))
        )
    return len(jobs)


async def _upsert_jobs(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    preserve_description: bool,
    *,
    detail_skipped: bool = False,
) -> None:
    table = JobPosting.__table__
    stmt = pg_insert(JobPosting).values(rows)
    new = stmt.excluded
    is_newer = new.last_seen_at > table.c.last_seen_at
    # Content is rewritten only by a newer scan that actually differs: an
    # unchanged job (same content_hash) keeps its stored text, so a rescan
    # does not re-write every description. The presence and timestamp
    # columns below are updated regardless.
    content_changed = and_(is_newer, new.content_hash.is_distinct_from(table.c.content_hash))
    set_: dict[str, Any] = {
        column: case((content_changed, new[column]), else_=table.c[column])
        for column in _CONTENT_COLUMNS
    }
    if detail_skipped:
        # The provider's per-job detail was not read this scan (Workday,
        # iCIMS read a bounded number per scan): a detail column this scan
        # left empty is unknown, so the stored value is kept; one the
        # listing itself supplied still wins.
        for column in DETAIL_COLUMNS:
            set_[column] = case(
                (content_changed, func.coalesce(new[column], table.c[column])),
                else_=table.c[column],
            )
    if preserve_description:
        # Other fields may legitimately have changed, but this scan could not
        # read the description, so the stored one is kept. content_hash is
        # still replaced (it was computed without the description), which
        # makes the next scan that can read it compare as changed and
        # restore full consistency.
        set_["description_text"] = table.c.description_text
    set_.update(_presence_state(new.last_seen_at))
    await db.execute(
        stmt.on_conflict_do_update(constraint="job_postings_board_id_external_id_key", set_=set_)
    )


async def _stamp_checked(db: AsyncSession, board_id: UUID, observed_at: datetime) -> None:
    await db.execute(
        update(JobPosting)
        .where(JobPosting.board_id == board_id, JobPosting.status == "open")
        .values(last_checked_at=func.greatest(JobPosting.last_checked_at, _at(observed_at)))
    )


async def _apply_absence(
    db: AsyncSession,
    board_id: UUID,
    scan: BoardScan,
    observed_at: datetime,
    lifecycle: LifecyclePolicy,
) -> int:
    """Counts one more absence for every open job this COMPLETE scan did not
    list, closing those that reach the threshold. Returns jobs closed."""
    at = _at(observed_at)
    missed = JobPosting.missed_scans + 1
    reaches_threshold = missed >= lifecycle.close_after_missed_scans
    stmt = (
        update(JobPosting)
        .where(
            JobPosting.board_id == board_id,
            JobPosting.status == "open",
            # A job seen at or after this scan was not absent as of it.
            JobPosting.last_seen_at < at,
        )
        .values(
            missed_since=func.coalesce(JobPosting.missed_since, at),
            missed_scans=missed,
            status=case((reaches_threshold, "closed"), else_=JobPosting.status),
            closed_at=case((reaches_threshold, at), else_=JobPosting.closed_at),
        )
        .returning(JobPosting.status)
    )
    if scan.seen_external_ids:
        stmt = stmt.where(JobPosting.external_id.not_in(scan.seen_external_ids))
    result = await db.execute(stmt)
    return sum(1 for status in result.scalars() if status == "closed")


async def _update_board_clock(
    db: AsyncSession,
    board_id: UUID,
    observed_at: datetime,
    complete: bool,
    absence_counted: bool,
) -> None:
    at = _at(observed_at)
    values: dict[str, Any] = {"last_checked_at": func.greatest(JobBoard.last_checked_at, at)}
    if complete:
        values["last_complete_scan_at"] = func.greatest(JobBoard.last_complete_scan_at, at)
    if absence_counted:
        values["last_absence_evaluated_at"] = at
    await db.execute(update(JobBoard).where(JobBoard.id == board_id).values(**values))


def _at(value: datetime) -> Any:
    return literal(value, type_=DateTime(timezone=True))
