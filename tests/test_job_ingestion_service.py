"""JobIngestionService: board selection, containment of per-board failures,
the shared budget/deadline, bounded concurrency, and the sink contract."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import pytest

from app.ats.base import JobBoardAdapter, ScanContext
from app.ats.greenhouse import GreenhouseAdapter
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    ApplyReport,
    ApplyStatus,
    BoardDiscoverySource,
    BoardRef,
    BoardScan,
    DiscoveredBoard,
    JobBoardPolicy,
    JobIngestionStatus,
    JobProvider,
    PersistErrorCode,
    ScanOutcome,
    ScanReason,
)
from app.services.job_ingestion import JobIngestionService, select_boards
from tests.ats_helpers import (
    ACME_ASHBY,
    ACME_GREENHOUSE,
    ACME_LEVER,
    VERIFIED,
    discovered,
    greenhouse_job,
    greenhouse_payload,
    job,
    json_response,
    scan,
    transport_for,
)


class RecordingSink:
    def __init__(self, status: ApplyStatus = ApplyStatus.APPLIED) -> None:
        self.accepted: list[tuple[DiscoveredBoard, BoardScan]] = []
        self.status = status

    async def accept(self, board: DiscoveredBoard, board_scan: BoardScan) -> ApplyReport:
        self.accepted.append((board, board_scan))
        return ApplyReport(status=self.status, jobs_upserted=len(board_scan.jobs))


class StubAdapter(JobBoardAdapter):
    """Returns a scripted scan; no network."""

    def __init__(self, provider: JobProvider, behavior) -> None:
        self.provider = provider
        self._behavior = behavior
        super().__init__()

    def allowed_hosts(self, ref):
        return frozenset()

    def listing_url(self, ref, *, skip=0, limit=None):  # pragma: no cover
        raise NotImplementedError

    async def _collect(self, ref, ctx, stats):  # pragma: no cover - scan() is overridden
        raise NotImplementedError

    def _entry_id(self, entry):  # pragma: no cover
        return None

    def _to_job(self, entry, external_id, text_budget):  # pragma: no cover
        raise NotImplementedError

    async def scan(self, ref: BoardRef, ctx: ScanContext, observed_at: datetime) -> BoardScan:
        return await self._behavior(ref, ctx, observed_at)


def stub_services(behavior, policy: JobBoardPolicy = DEFAULT_JOB_BOARD_POLICY):
    adapters = {p: StubAdapter(p, behavior) for p in JobProvider}
    return JobIngestionService(policy=policy, adapters=adapters)


async def ok_scan(ref, ctx, observed_at):
    return scan([job("1")], observed_at=observed_at, ref=ref)


# --- selection --------------------------------------------------------------


def test_select_boards_dedupes_orders_by_source_then_caps():
    weak = discovered(ACME_GREENHOUSE, BoardDiscoverySource.SITE_LINK, "https://a.com/x")
    strong_same = discovered(ACME_GREENHOUSE, BoardDiscoverySource.CAREERS_PAGE_LINK)
    lever = discovered(ACME_LEVER, BoardDiscoverySource.SITE_LINK)
    ashby = discovered(ACME_ASHBY, BoardDiscoverySource.CAREERS_PAGE_LINK)
    extra = discovered(BoardRef(JobProvider.LEVER, "zeta"), BoardDiscoverySource.SITE_LINK)

    selected, skipped = select_boards([weak, lever, strong_same, ashby, extra], limit=3)

    assert [b.ref for b in selected] == [ACME_ASHBY, ACME_GREENHOUSE, ACME_LEVER]
    assert skipped == 1
    # Deterministic: input order must not matter.
    again, _ = select_boards([extra, ashby, lever, weak, strong_same], limit=3)
    assert [b.ref for b in again] == [b.ref for b in selected]


@pytest.mark.parametrize("weak_first", [True, False])
def test_select_boards_keeps_the_strongest_source_whatever_the_input_order(weak_first):
    weak = discovered(ACME_LEVER, BoardDiscoverySource.SITE_LINK, "https://acme.com/")
    strong = discovered(
        ACME_LEVER, BoardDiscoverySource.CAREERS_PAGE_LINK, "https://acme.com/careers"
    )
    selected, skipped = select_boards([weak, strong] if weak_first else [strong, weak], limit=3)

    assert skipped == 0 and len(selected) == 1
    assert selected[0].source is BoardDiscoverySource.CAREERS_PAGE_LINK
    assert selected[0].discovered_from_url == "https://acme.com/careers"


def test_select_boards_keeps_the_first_of_equally_strong_duplicates():
    first = discovered(ACME_LEVER, BoardDiscoverySource.SITE_LINK, "https://acme.com/a")
    second = discovered(ACME_LEVER, BoardDiscoverySource.SITE_LINK, "https://acme.com/b")
    (selected,), _ = select_boards([first, second], limit=3)
    assert selected.discovered_from_url == "https://acme.com/a"


def test_duplicates_do_not_use_up_the_board_cap():
    boards = [
        discovered(ACME_LEVER, BoardDiscoverySource.SITE_LINK),
        discovered(ACME_LEVER, BoardDiscoverySource.CAREERS_PAGE_LINK),
        discovered(ACME_ASHBY, BoardDiscoverySource.SITE_LINK),
    ]
    selected, skipped = select_boards(boards, limit=2)
    assert [b.ref for b in selected] == [ACME_LEVER, ACME_ASHBY] and skipped == 0


def test_select_boards_handles_empty_input():
    assert select_boards([], limit=3) == ([], 0)


async def test_no_boards_means_no_work_and_no_sink_calls():
    sink = RecordingSink()
    result = await JobIngestionService().run([], sink)
    assert result.status is JobIngestionStatus.NO_BOARDS and result.boards == []
    assert sink.accepted == []


# --- end to end over a mock transport -----------------------------------------


async def test_scans_boards_through_adapters_and_delivers_each_to_the_sink():
    payload = greenhouse_payload([greenhouse_job(1), greenhouse_job(2)])
    seen_hosts: list[str] = []

    def handler(request):
        seen_hosts.append(request.url.host)
        return json_response(payload)

    service = JobIngestionService(
        transport=transport_for(handler),
        adapters={JobProvider.GREENHOUSE: GreenhouseAdapter(VERIFIED)},
    )
    sink = RecordingSink()
    result = await service.run([discovered(ACME_GREENHOUSE)], sink)

    assert result.status is JobIngestionStatus.OK
    (report,) = result.boards
    assert (report.outcome, report.persistence, report.jobs_normalized) == (
        ScanOutcome.COMPLETE,
        ApplyStatus.APPLIED,
        2,
    )
    assert seen_hosts == ["boards-api.greenhouse.io"]
    assert len(sink.accepted) == 1


# --- containment ----------------------------------------------------------------


async def test_one_failing_adapter_does_not_affect_other_boards():
    async def behavior(ref, ctx, observed_at):
        if ref.provider is JobProvider.LEVER:
            raise RuntimeError("adapter bug with secret detail")
        return await ok_scan(ref, ctx, observed_at)

    sink = RecordingSink()
    result = await stub_services(behavior).run(
        [discovered(ACME_GREENHOUSE), discovered(ACME_LEVER)], sink
    )

    by_provider = {r.provider: r for r in result.boards}
    assert by_provider[JobProvider.GREENHOUSE].outcome is ScanOutcome.COMPLETE
    lever = by_provider[JobProvider.LEVER]
    assert (lever.outcome, lever.reason) == (ScanOutcome.FAILED, ScanReason.UNEXPECTED_ERROR)
    assert "secret" not in repr(result)
    assert result.status is JobIngestionStatus.PARTIAL
    assert len(sink.accepted) == 2  # the failed scan is still delivered (recorded)


async def test_a_raising_sink_is_contained_and_reported():
    class ExplodingSink:
        async def accept(self, board, board_scan):
            raise RuntimeError("db down")

    result = await stub_services(ok_scan).run([discovered(ACME_GREENHOUSE)], ExplodingSink())
    (report,) = result.boards
    assert report.persistence is ApplyStatus.PERSIST_FAILED
    assert result.status is JobIngestionStatus.FAILED
    assert report.persistence_error is PersistErrorCode.UNEXPECTED_ERROR


async def test_the_sink_backstop_logs_the_error_class_but_never_its_text(caplog):
    """A misbehaving sink might raise a database error whose text echoes a
    scraped description; the service must not copy that into the log."""
    secret = "SCRAPED-DESCRIPTION-SENTINEL"

    class LeakySink:
        async def accept(self, board, board_scan):
            raise RuntimeError(f"INSERT failed [parameters: ('{secret}',)]")

    with caplog.at_level(logging.DEBUG):
        await stub_services(ok_scan).run([discovered(ACME_GREENHOUSE)], LeakySink())

    (record,) = [r for r in caplog.records if r.getMessage() == "job_ingest.sink_error"]
    assert record.exc_info is None
    assert record.extra_fields == {"error_class": "RuntimeError"}
    assert secret not in caplog.text


async def test_unregistered_provider_fails_that_board_only():
    service = JobIngestionService(
        adapters={JobProvider.GREENHOUSE: StubAdapter(JobProvider.GREENHOUSE, ok_scan)}
    )
    result = await service.run(
        [discovered(ACME_GREENHOUSE), discovered(ACME_ASHBY)], RecordingSink()
    )
    reasons = {r.provider: r.reason for r in result.boards}
    assert reasons[JobProvider.ASHBY] is ScanReason.UNEXPECTED_ERROR
    assert reasons[JobProvider.GREENHOUSE] is None


# --- limits -------------------------------------------------------------------------


async def test_overall_deadline_fails_slow_boards_without_hanging():
    async def slow(ref, ctx, observed_at):
        await asyncio.sleep(10)

    policy = JobBoardPolicy(overall_timeout_seconds=0.05)
    result = await asyncio.wait_for(
        stub_services(slow, policy).run([discovered(ACME_GREENHOUSE)], RecordingSink()), timeout=2
    )
    (report,) = result.boards
    assert (report.outcome, report.reason) == (ScanOutcome.FAILED, ScanReason.BUDGET_EXHAUSTED)


async def test_board_concurrency_is_bounded():
    active = peak = 0

    async def tracking(ref, ctx, observed_at):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return await ok_scan(ref, ctx, observed_at)

    policy = JobBoardPolicy(max_boards=3, max_concurrent_boards=1)
    boards = [discovered(BoardRef(JobProvider.GREENHOUSE, f"b{i}")) for i in range(3)]
    await stub_services(tracking, policy).run(boards, RecordingSink())
    assert peak == 1


async def test_request_budget_is_shared_across_boards():
    """Two boards, a budget of one request: the first scan uses it, the
    second must fail with budget_exhausted rather than exceed the cap."""
    payload = greenhouse_payload([greenhouse_job(1)])
    policy = JobBoardPolicy(max_total_requests=1, max_concurrent_boards=1)
    service = JobIngestionService(
        policy=policy,
        transport=transport_for(lambda r: json_response(payload)),
        adapters={JobProvider.GREENHOUSE: GreenhouseAdapter(VERIFIED)},
    )
    boards = [discovered(BoardRef(JobProvider.GREENHOUSE, t)) for t in ("aaa", "bbb")]
    result = await service.run(boards, RecordingSink())

    outcomes = sorted((r.token, r.outcome.value) for r in result.boards)
    assert outcomes == [("aaa", "complete"), ("bbb", "failed")]
    assert result.boards[1].reason is ScanReason.BUDGET_EXHAUSTED


async def test_boards_beyond_the_cap_are_counted_as_skipped():
    policy = JobBoardPolicy(max_boards=2)
    boards = [discovered(BoardRef(JobProvider.GREENHOUSE, f"b{i}")) for i in range(5)]
    sink = RecordingSink()
    result = await stub_services(ok_scan, policy).run(boards, sink)
    assert (len(result.boards), result.boards_skipped, len(sink.accepted)) == (2, 3, 2)


@pytest.mark.parametrize(
    ("outcomes", "status"),
    [
        ([ScanOutcome.COMPLETE], JobIngestionStatus.OK),
        ([ScanOutcome.COMPLETE, ScanOutcome.INCOMPLETE], JobIngestionStatus.PARTIAL),
        ([ScanOutcome.COMPLETE, ScanOutcome.FAILED], JobIngestionStatus.PARTIAL),
        ([ScanOutcome.FAILED, ScanOutcome.FAILED], JobIngestionStatus.FAILED),
        ([ScanOutcome.INCOMPLETE], JobIngestionStatus.PARTIAL),
    ],
)
async def test_overall_status(outcomes, status):
    queue = list(outcomes)

    async def scripted(ref, ctx, observed_at):
        outcome = queue.pop(0)
        return BoardScan(ref=ref, observed_at=observed_at, outcome=outcome)

    policy = JobBoardPolicy(max_concurrent_boards=1)
    boards = [discovered(BoardRef(JobProvider.GREENHOUSE, f"b{i}")) for i in range(len(outcomes))]
    result = await stub_services(scripted, policy).run(boards, RecordingSink())
    assert result.status is status
