"""JobIngestionService and candidate proof around per-job detail reads: the
described-jobs lookup runs only for providers that read details, never
stalls a scan, and discovery's searched roles reach the adapter."""

from __future__ import annotations

import asyncio

from app.ats.workday import WorkdayAdapter
from app.domain.job_board import BoardRef, JobProvider
from app.services import job_ingestion
from app.services.job_ingestion import JobIngestionService
from tests.ats_helpers import ACME_GREENHOUSE, discovered, job, scan
from tests.test_job_ingestion_service import RecordingSink, StubAdapter

WD = BoardRef(JobProvider.WORKDAY, "acme/AcmeCareers", "wd5")


class Lookup:
    def __init__(self, answer=frozenset({"JR1"}), delay: float = 0.0) -> None:
        self.asked: list[BoardRef] = []
        self.answer = answer
        self.delay = delay

    async def described(self, ref: BoardRef) -> frozenset[str]:
        self.asked.append(ref)
        await asyncio.sleep(self.delay)
        return self.answer


def service(lookup, seen: list):
    async def behavior(ref, ctx, observed_at):
        seen.append((ref, ctx.described, ctx.prefer))
        return scan([job("1")], observed_at=observed_at, ref=ref)

    adapters = {p: StubAdapter(p, behavior) for p in JobProvider}
    adapters[JobProvider.WORKDAY].reads_details = True
    return JobIngestionService(adapters=adapters, described=lookup)


async def test_lookup_runs_only_for_providers_that_read_details():
    lookup, seen = Lookup(), []
    await service(lookup, seen).run([discovered(WD), discovered(ACME_GREENHOUSE)], RecordingSink())

    assert lookup.asked == [WD]
    described = {ref: known for ref, known, _ in seen}
    assert described[WD] == frozenset({"JR1"})
    assert described[ACME_GREENHOUSE] == frozenset()


async def test_a_slow_lookup_is_abandoned_and_the_scan_still_runs(monkeypatch):
    monkeypatch.setattr(job_ingestion, "_DESCRIBED_LOOKUP_TIMEOUT_SECONDS", 0.01)
    lookup, seen = Lookup(delay=1.0), []
    result = await service(lookup, seen).run([discovered(WD)], RecordingSink())
    assert [known for _, known, _ in seen] == [frozenset()]
    assert len(result.boards) == 1


async def test_without_a_lookup_nothing_counts_as_described():
    seen: list = []
    await service(None, seen).run([discovered(WD)], RecordingSink())
    assert [known for _, known, _ in seen] == [frozenset()]


async def test_scan_boards_hands_prefer_to_detail_reading_adapters():
    seen: list = []

    def prefer(title: str) -> bool:
        return "Engineer" in title

    await service(Lookup(), seen).scan_boards([WD, ACME_GREENHOUSE], prefer=prefer)
    by_ref = {ref: p for ref, _, p in seen}
    assert by_ref[WD] is prefer
    assert by_ref[ACME_GREENHOUSE] is None  # no detail reads there anyway


def test_which_providers_read_details():
    from app.ats.registry import default_adapters

    readers = {p for p, a in default_adapters().items() if a.reads_details}
    assert readers == {
        JobProvider.WORKDAY,
        JobProvider.ICIMS,
        JobProvider.SMARTRECRUITERS,
        JobProvider.GREENHOUSE,  # only boards too large to list with their texts
    }
    assert WorkdayAdapter.reads_details is True


async def test_candidate_proof_prefers_the_searched_roles():
    """Proof scans each board once per run and asks for detail reads of
    the postings that match the roles it searched (whose text it reads)."""
    from app.services.candidate_proof import CandidateProof

    captured: list = []

    class Scanner:
        async def scan_boards(self, refs, *, prefer=None, search=None):
            captured.append(prefer)
            return {}

    proof = CandidateProof.__new__(CandidateProof)
    proof._scanner = Scanner()
    proof._scans = {}
    await proof._scan(WD, None, ("Backend Engineer",))
    await proof._scan(WD, None, ("Backend Engineer",))  # shared: scanned once

    (prefer,) = captured
    assert prefer("Senior Backend Engineer") is True
    assert prefer("Office Manager") is False


async def test_candidate_proof_without_roles_reads_no_preference():
    from app.services.candidate_proof import CandidateProof

    captured: list = []

    class Scanner:
        async def scan_boards(self, refs, *, prefer=None, search=None):
            captured.append(prefer)
            return {}

    proof = CandidateProof.__new__(CandidateProof)
    proof._scanner = Scanner()
    proof._scans = {}
    await proof._scan(WD, None, ())
    assert captured == [None]
