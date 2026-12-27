"""The searches that need only the plan start while the competitor stage
runs; the parts that read the competitors wait for them. The result is the
same as running the stages one after another."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.domain.llm import LLMError
from app.domain.olostep import SearchHit
from app.pipelines.founder_customers.core.runner import CustomerSearchPipeline, result_to_dict
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.core.steps import default_stages
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.steps.companies.leads import GITHUB, JOB_POSTS, Lead
from app.pipelines.founder_customers.steps.companies.sources.base import LeadContext
from app.pipelines.founder_customers.steps.companies.stage import CandidateStage
from app.pipelines.founder_customers.steps.competitors.stage import (
    MODEL_FAILED_NOTE,
    CompetitorStage,
)
from app.pipelines.founder_customers.steps.gather.stage import GatherStage
from app.pipelines.founder_customers.steps.investors.stage import InvestorStage
from app.pipelines.founder_customers.steps.one_list.stage import OneListStage
from tests.founder_customers.test_companies import POLICY, brief, lead
from tests.founder_customers.test_competitors import (
    HITS,
    PICKS,
    QUERIES,
    FakeModel,
    FakeOlostep,
    web,
)
from tests.founder_customers.test_investors import HITS as NEWS
from tests.founder_customers.test_investors import KILLERCODA, KODEKLOUD
from tests.founder_customers.test_investors import PICKS as INVESTOR_PICKS
from tests.founder_customers.test_plan import GOOD

# Long enough for any fake here; the stages one after another would wait forever.
WAIT_SECONDS = 5
ALL_HITS: list[SearchHit] = [*HITS[QUERIES[0]], *HITS[QUERIES[1]]]


class SetsPlan:
    name = "plan"

    async def run(self, state: SearchState) -> None:
        state.plan = SearchPlan(**GOOD)


class GatedOlostep:
    """Answers the competitor searches only once something opened the gate."""

    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.gate = gate

    async def search(self, query: str) -> list[SearchHit]:
        if self.gate is not None:
            await self.gate.wait()
        return ALL_HITS


class OpensGate:
    """A source that needs only the plan, like GitHub or web search."""

    name = GITHUB

    def __init__(self, gate: asyncio.Event, ends_after: asyncio.Event | None = None) -> None:
        self.gate = gate
        self.ends_after = ends_after
        self.failed = False

    async def find(self, context: LeadContext) -> list[Lead]:
        self.gate.set()
        if self.ends_after is not None:
            await self.ends_after.wait()
        return [lead(source=GITHUB, domain="plan-only.io")]


class ReadsCompetitors:
    """A source that searches with the competitors, like saved data."""

    name = JOB_POSTS

    def __init__(self) -> None:
        self.failed = False
        self.seen: list[str] = []
        self.done = asyncio.Event()

    async def find(self, context: LeadContext) -> list[Lead]:
        self.seen = [c.name for c in await context.competitors()]
        self.done.set()
        return [lead(domain="after.io"), lead(domain="kodekloud.com")]


def stages(competitors: CompetitorStage, sources: list[Any]) -> list[Any]:
    return [
        SetsPlan(),
        competitors,
        GatherStage([CandidateStage(sources, POLICY)]),
        OneListStage(None, None, None, POLICY),
    ]


async def run(pipeline: CustomerSearchPipeline, events: list[dict[str, Any]]) -> SearchState:
    async def report(event: dict[str, Any]) -> None:
        events.append(event)

    async with asyncio.timeout(WAIT_SECONDS):
        return await pipeline.run(brief(website="https://labsprint.example"), on_progress=report)


async def test_a_source_that_needs_only_the_plan_starts_before_competitors_are_found():
    gate = asyncio.Event()
    reads = ReadsCompetitors()
    competitors = CompetitorStage(web(GatedOlostep(gate)), FakeModel(PICKS), POLICY)
    events: list[dict[str, Any]] = []

    state = await run(CustomerSearchPipeline(stages(competitors, [OpensGate(gate), reads])), events)

    assert state.competitors
    assert reads.seen == [c.name for c in state.competitors]
    assert [lead.domain for lead in state.leads] == ["plan-only.io", "after.io", "kodekloud.com"]
    assert [(e["stage"], e["state"]) for e in events] == [
        ("plan", "started"),
        ("plan", "done"),
        ("competitors", "started"),
        ("customers", "started"),
        ("competitors", "done"),
        ("customers", "done"),
        ("one_list", "started"),
        ("one_list", "done"),
    ]
    assert [t["stage"] for t in state.timings] == [
        "plan",
        "competitors",
        "companies",
        "customers",
        "one_list",
    ]


class OneAfterAnother(CompetitorStage):
    finds_competitors = False


async def test_the_result_is_the_same_as_running_the_stages_one_after_another():
    async def result(stage_class: type[CompetitorStage]) -> dict[str, Any]:
        # The plan-only source ends last, so the order can't come from who ended first.
        reads = ReadsCompetitors()
        sources = [OpensGate(asyncio.Event(), ends_after=reads.done), reads]
        competitors = stage_class(web(GatedOlostep()), FakeModel(PICKS), POLICY)
        state = await run(CustomerSearchPipeline(stages(competitors, sources)), [])
        stored = result_to_dict(state)
        return {**stored, "timings": [t["stage"] for t in stored["timings"]]}

    together = await result(CompetitorStage)
    one_by_one = await result(OneAfterAnother)

    assert together == one_by_one
    assert together["customers"]
    assert "kodekloud.com" not in str(together["customers"])


class NotesEarly:
    name = "customers"

    def __init__(self, gate: asyncio.Event) -> None:
        self.gate = gate

    async def run(self, state: SearchState) -> None:
        state.notes.append("A search alongside wrote first.")
        self.gate.set()


async def test_the_competitor_note_keeps_its_place_before_later_stages_notes():
    gate = asyncio.Event()
    failing = FakeModel(LLMError("down"))
    competitors = CompetitorStage(web(GatedOlostep(gate)), failing, POLICY)

    state = await run(CustomerSearchPipeline([SetsPlan(), competitors, NotesEarly(gate)]), [])

    assert state.notes == [MODEL_FAILED_NOTE, "A search alongside wrote first."]


class Crashes:
    name = "competitors"
    finds_competitors = True

    async def run(self, state: SearchState) -> None:
        await asyncio.sleep(0)
        raise RuntimeError("boom")


class WaitsLong:
    name = "customers"

    def __init__(self) -> None:
        self.cancelled = False

    async def run(self, state: SearchState) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_a_crash_in_the_competitor_stage_fails_the_search_and_stops_the_rest():
    alongside = WaitsLong()

    with pytest.raises(RuntimeError, match="boom"):
        await run(CustomerSearchPipeline([Crashes(), alongside]), [])

    assert alongside.cancelled


async def test_the_investor_stage_waits_for_the_competitors():
    olostep = FakeOlostep(NEWS)
    stage = InvestorStage(web(olostep), FakeModel(INVESTOR_PICKS), None, POLICY)
    state = SearchState(brief=brief())
    state.competitors_known.clear()

    running = asyncio.create_task(stage.run(state))
    for _ in range(5):
        await asyncio.sleep(0)
    assert olostep.queries == []
    state.competitors = [KILLERCODA, KODEKLOUD]
    state.competitors_known.set()
    await asyncio.wait_for(running, WAIT_SECONDS)

    assert olostep.queries
    assert state.investors


def test_the_customer_searches_start_alongside_the_competitor_stage():
    built = default_stages(llm=None, search=None, policy=POLICY)
    names = [stage.name for stage in built]
    competitor_stage = built[1]

    assert names[1:3] == ["competitors", "customers"]
    assert getattr(competitor_stage, "finds_competitors", False)
