"""Orchestrates job-board ingestion for one research run: picks which
discovered boards to scan, runs each adapter under one shared budget and
deadline, and hands every finished scan to a sink for persistence.

Contract: run() never raises (other than cancellation). A board that fails
- in its adapter, on a deadline, or in the sink - becomes a report entry,
not an exception, so the research run is never failed by job ingestion and
one bad board never affects another. This service never touches Postgres;
the sink does, and is supplied by the caller."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

import httpx

from app.ats.base import JobBoardAdapter, ScanContext
from app.ats.registry import default_adapters
from app.domain.budget import JobBoardBudget
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    ApplyReport,
    ApplyStatus,
    BoardRef,
    BoardReport,
    BoardScan,
    DescribedJobs,
    DiscoveredBoard,
    JobBoardPolicy,
    JobIngestionResult,
    JobIngestionStatus,
    JobProvider,
    JobScanSink,
    PersistErrorCode,
    ScanOutcome,
    ScanReason,
    board_priority_key,
)
from app.net.fetcher import SafeFetcher

logger = logging.getLogger(__name__)

# The described-jobs lookup is one indexed query; past this it is skipped
# (details are then read as if nothing were stored) rather than eating the
# scan's deadline.
_DESCRIBED_LOOKUP_TIMEOUT_SECONDS = 5.0


class JobIngestionService:
    def __init__(
        self,
        *,
        policy: JobBoardPolicy = DEFAULT_JOB_BOARD_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
        adapters: dict[JobProvider, JobBoardAdapter] | None = None,
        described: DescribedJobs | None = None,
    ) -> None:
        self._policy = policy
        self._transport = transport
        self._adapters = adapters if adapters is not None else default_adapters()
        # Which stored postings already have a description, so their detail
        # is not read again. None: every chosen job's detail is read.
        self._described = described

    async def run(self, boards: Sequence[DiscoveredBoard], sink: JobScanSink) -> JobIngestionResult:
        selected, skipped = select_boards(boards, self._policy.max_boards)
        if not selected:
            return JobIngestionResult(status=JobIngestionStatus.NO_BOARDS, boards=[])

        logger.info(
            "job_ingest.started",
            extra={"extra_fields": {"boards": len(selected), "boards_skipped": skipped}},
        )
        fetcher = SafeFetcher(self._policy, transport=self._transport)
        ctx = ScanContext(fetcher=fetcher, budget=JobBoardBudget(self._policy), policy=self._policy)
        semaphore = asyncio.Semaphore(self._policy.max_concurrent_boards)

        async def process(board: DiscoveredBoard) -> BoardReport:
            async with semaphore:
                return await self._process_board(board, ctx, sink)

        try:
            reports = list(await asyncio.gather(*(process(board) for board in selected)))
        except Exception:
            # Per-board failures are already contained; this is the backstop
            # for a bug in the orchestration itself.
            logger.exception("job_ingest.failed")
            return JobIngestionResult(
                status=JobIngestionStatus.FAILED, boards=[], boards_skipped=skipped
            )
        finally:
            await fetcher.aclose()

        result = JobIngestionResult(
            status=_overall_status(reports), boards=reports, boards_skipped=skipped
        )
        logger.info(
            "job_ingest.completed",
            extra={"extra_fields": {"status": result.status.value, "boards": len(reports)}},
        )
        return result

    async def scan_boards(
        self,
        refs: Sequence[BoardRef],
        *,
        prefer: Callable[[str], bool] | None = None,
        search: str | None = None,
    ) -> dict[BoardRef, BoardScan]:
        """Scans without persisting, under one budget and deadline. For a
        caller that must read the postings before it can say which domain the
        board belongs to (company discovery); it delivers with `deliver`.
        `prefer` limits per-job detail reads to the titles it accepts (the
        searched roles). `search`: list only what matches, where a board can
        be searched."""
        unique = list(dict.fromkeys(refs))
        if not unique:
            return {}
        fetcher = SafeFetcher(self._policy, transport=self._transport)
        ctx = ScanContext(
            fetcher=fetcher,
            budget=JobBoardBudget(self._policy),
            policy=self._policy,
            search=search,
        )
        semaphore = asyncio.Semaphore(self._policy.max_concurrent_boards)

        async def scan(ref: BoardRef) -> BoardScan:
            async with semaphore:
                return await self._scan(ref, ctx, prefer=prefer)

        try:
            scans = await asyncio.gather(*(scan(ref) for ref in unique))
        finally:
            await fetcher.aclose()
        return dict(zip(unique, scans, strict=True))

    async def _process_board(
        self, board: DiscoveredBoard, ctx: ScanContext, sink: JobScanSink
    ) -> BoardReport:
        scan = await self._scan(board.ref, ctx)
        applied = await deliver(sink, board, scan)
        logger.info(
            "job_ingest.board_scanned",
            extra={
                "extra_fields": {
                    "provider": board.ref.provider.value,
                    "region": board.ref.region,
                    "token": board.ref.token,  # validated by app.ats.detector
                    "outcome": scan.outcome.value,
                    "reason": scan.reason.value if scan.reason else None,
                    "persistence": applied.status.value,
                    "entries": scan.stats.entries_seen,
                }
            },
        )
        return _report(board, scan, applied)

    async def _scan(
        self, ref: BoardRef, ctx: ScanContext, *, prefer: Callable[[str], bool] | None = None
    ) -> BoardScan:
        observed_at = datetime.now(UTC)
        adapter = self._adapters.get(ref.provider)
        if adapter is None:
            return BoardScan.failed(ref, observed_at, ScanReason.UNEXPECTED_ERROR)
        if adapter.reads_details:
            # Per board: the shared fetcher and budget, plus what this board
            # already has stored and which titles to read first.
            ctx = dataclasses.replace(ctx, described=await self._known(ref), prefer=prefer)
        try:
            return await asyncio.wait_for(
                adapter.scan(ref, ctx, observed_at), timeout=ctx.budget.remaining_time()
            )
        except TimeoutError:
            return BoardScan.failed(ref, observed_at, ScanReason.BUDGET_EXHAUSTED)
        except Exception:
            # An adapter bug must cost one board, not the run. Detail goes
            # to the log; the persisted reason stays generic.
            logger.exception(
                "job_ingest.scan_error",
                extra={"extra_fields": {"provider": ref.provider.value}},
            )
            return BoardScan.failed(ref, observed_at, ScanReason.UNEXPECTED_ERROR)

    async def _known(self, ref: BoardRef) -> frozenset[str]:
        if self._described is None:
            return frozenset()
        try:
            return await asyncio.wait_for(
                self._described.described(ref), timeout=_DESCRIBED_LOOKUP_TIMEOUT_SECONDS
            )
        except TimeoutError:
            return frozenset()


def select_boards(
    boards: Sequence[DiscoveredBoard], limit: int
) -> tuple[list[DiscoveredBoard], int]:
    """Deduplicated, strongest-source-first, deterministic, capped. A page
    that links many unrelated boards (a portfolio or aggregator site) can
    therefore cost at most `limit` boards. When the same board appears more
    than once, the occurrence with the strongest source is kept (the first
    one on a tie), so its provenance is never weakened by input order."""
    strongest: dict[BoardRef, DiscoveredBoard] = {}
    for board in boards:
        current = strongest.get(board.ref)
        if current is None or board.source.rank > current.source.rank:
            strongest[board.ref] = board
    ordered = sorted(strongest.values(), key=board_priority_key)
    return ordered[:limit], max(0, len(ordered) - limit)


async def deliver(sink: JobScanSink, board: DiscoveredBoard, scan: BoardScan) -> ApplyReport:
    try:
        return await sink.accept(board, scan)
    except Exception as exc:
        # The sink contract says it does not raise; this is the backstop. Log
        # the class only: a database error's text can echo scraped content.
        logger.error(
            "job_ingest.sink_error",
            extra={"extra_fields": {"error_class": type(exc).__name__}},
        )
        return ApplyReport(
            status=ApplyStatus.PERSIST_FAILED, error_code=PersistErrorCode.UNEXPECTED_ERROR
        )


def _report(board: DiscoveredBoard, scan: BoardScan, applied: ApplyReport) -> BoardReport:
    return BoardReport(
        provider=board.ref.provider,
        region=board.ref.region,
        token=board.ref.token,
        outcome=scan.outcome,
        reason=scan.reason,
        persistence=applied.status,
        persistence_error=applied.error_code,
        entries_seen=scan.stats.entries_seen,
        jobs_normalized=scan.stats.jobs_normalized,
        dropped_malformed=scan.stats.dropped_malformed,
        requests_made=scan.stats.requests_made,
        jobs_closed=applied.jobs_closed,
        absence_counted=applied.absence_counted,
    )


def _overall_status(reports: Sequence[BoardReport]) -> JobIngestionStatus:
    def usable(report: BoardReport) -> bool:
        return report.persistence not in (ApplyStatus.PERSIST_FAILED, ApplyStatus.CLAIM_LOST) and (
            report.outcome != ScanOutcome.FAILED
        )

    def clean(report: BoardReport) -> bool:
        return usable(report) and report.outcome == ScanOutcome.COMPLETE

    if all(clean(report) for report in reports):
        return JobIngestionStatus.OK
    if not any(usable(report) for report in reports):
        return JobIngestionStatus.FAILED
    return JobIngestionStatus.PARTIAL
