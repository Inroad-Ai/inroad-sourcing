"""Cron that keeps the job index fresh: re-scans the boards whose owner
company discovery proved, oldest check first, a bounded batch per run, so a
match can answer from job_postings instead of searching. Does nothing unless
JOB_INDEX_REFRESH_ENABLED, re-checked on every run. Its fixed job id keeps it
to one run at a time across workers."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from arq.cron import CronJob, cron

from app.core import intake_log
from app.core.database import async_session_factory
from app.core.settings import settings
from app.db import job_ingest as job_ingest_db
from app.db import job_reads
from app.db.persist_error import classify_persist_error
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    ApplyReport,
    ApplyStatus,
    BoardDiscoverySource,
    BoardRef,
    BoardScan,
    DiscoveredBoard,
    JobIngestionResult,
    JobProvider,
    ScanOutcome,
)
from app.jobs.described_jobs import DbDescribedJobs
from app.jobs.intake_runs import tracked
from app.services.job_ingestion import JobIngestionService

logger = logging.getLogger(__name__)

JOB_ID = "refresh-job-index"
STALE_AFTER = timedelta(hours=12)
JOB_TIMEOUT_SECONDS = 600


class IndexRefreshSink:
    """Persists each scan under the domain the board is already tied to. The
    weakest source is passed, so the stored association is never changed:
    job_ingest keeps the stronger of the two."""

    def __init__(self, domains: dict[BoardRef, str]) -> None:
        self._domains = domains

    async def accept(self, board: DiscoveredBoard, scan: BoardScan) -> ApplyReport:
        try:
            async with async_session_factory() as db:
                report = await job_ingest_db.apply_board_scan(
                    db,
                    research_run_id=None,
                    domain=self._domains[board.ref],
                    board=board,
                    scan=scan,
                )
                await db.commit()
                return report
        except Exception as exc:
            code, sqlstate = classify_persist_error(exc)
            logger.error(
                "job_index.persist_failed",
                extra={
                    "extra_fields": {
                        "provider": board.ref.provider.value,
                        "error_code": code.value,
                        "error_class": type(exc).__name__,
                        "sqlstate": sqlstate,
                    }
                },
            )
            return ApplyReport(status=ApplyStatus.PERSIST_FAILED, error_code=code)


def _report(result: JobIngestionResult) -> None:
    bad = [
        str(b.persistence_error or b.reason or b.outcome)
        for b in result.boards
        if b.persistence is ApplyStatus.PERSIST_FAILED or b.outcome is ScanOutcome.FAILED
    ]
    intake_log.report(
        reason=max(set(bad), key=bad.count) if bad else None,
        requests=sum(b.requests_made for b in result.boards),
        read=len(result.boards) - len(bad),
        failed=len(bad),
        found=sum(b.jobs_normalized for b in result.boards),
    )


@tracked("job_index", label="Company job boards", group="Jobs", flag="job_index_refresh_enabled")
async def refresh_job_index(ctx: dict[str, Any]) -> None:
    if not settings.job_index_refresh_enabled:
        return
    limit = settings.job_index_refresh_boards_per_run
    async with async_session_factory() as db:
        rows = await job_reads.stale_index_boards(
            db, checked_before=datetime.now(UTC) - STALE_AFTER, limit=limit
        )
    domains = {
        BoardRef(provider=JobProvider(row.provider), token=row.board_token, region=row.region): (
            row.domain
        )
        for row in rows
    }
    boards = [DiscoveredBoard(ref=ref, source=BoardDiscoverySource.POSTING_LINK) for ref in domains]
    # Background, so detail reads may use more of the refresh's long deadline:
    # each stale board can fill up to max_detail_reads_per_board descriptions.
    policy = replace(
        DEFAULT_JOB_BOARD_POLICY,
        max_boards=limit,
        overall_timeout_seconds=480.0,
        max_total_detail_requests=limit * DEFAULT_JOB_BOARD_POLICY.max_detail_reads_per_board,
    )
    result = await JobIngestionService(
        policy=policy, described=DbDescribedJobs(async_session_factory)
    ).run(boards, IndexRefreshSink(domains))
    _report(result)
    logger.info(
        "job_index.refreshed",
        extra={"extra_fields": {"boards": len(boards), "status": result.status.value}},
    )


def cron_job() -> CronJob:
    """Shared by the production and local workers, like hn_intake's."""
    return cron(
        refresh_job_index,
        minute={7, 37},
        run_at_startup=False,
        unique=True,
        job_id=JOB_ID,
        timeout=JOB_TIMEOUT_SECONDS,
    )
