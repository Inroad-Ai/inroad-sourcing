"""The first people show early: a few searches go out before the plan is made,
pages are read before every search is back, and the first page is named alone."""

from __future__ import annotations

import asyncio

from app.domain.llm import LLMCallBudget
from app.domain.web_provider import SearchHit
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.runner import PeopleSearchPipeline
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.steps.gates.stage import GatesStage
from app.pipelines.people_search.steps.pages.stage import PagesStage
from app.pipelines.people_search.steps.plan.rules import early_queries
from app.pipelines.people_search.steps.search.stage import SearchStage
from tests.people_search.fakes import EVENT_PAGE, PLAN, FakeModel, brief

POLICY = PeopleSearchPolicy()
OWN_WORDS = "Product managers at fintech startups"
# Far above what a passing test needs: only a deadlock reaches it.
LIMIT = 5


class Search:
    """One event page for each search. Those in the plan's words wait for
    `release`; with `stuck`, every search does."""

    is_down = False

    def __init__(self, stuck: bool = False) -> None:
        self.stuck = stuck
        self.asked: list[str] = []
        self.cancelled = 0
        self.release = asyncio.Event()

    async def search(self, query: str) -> list[SearchHit]:
        self.asked.append(query)
        number = len(self.asked)
        if self.stuck or not query.startswith(OWN_WORDS):
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        return [SearchHit(url=f"https://e{number}.example/x", title=f"Speakers of night{number}")]


class Pages:
    async def read(self, url: str) -> str:
        return EVENT_PAGE


class Plan:
    name = "plan"

    def __init__(self, search: Search, vague: bool = False) -> None:
        self._search = search
        self._vague = vague
        self.asked_before: list[str] = []

    async def run(self, state: SearchState) -> None:
        await asyncio.sleep(0)
        self.asked_before = list(self._search.asked)
        state.plan = SearchPlan.model_validate(PLAN)
        state.place, state.roles = "Karachi", ["Product Manager"]
        state.needs_detail = self._vague


def _pipeline(search: Search, plan: Plan) -> tuple[PeopleSearchPipeline, FakeModel]:
    budget = LLMCallBudget(POLICY.max_llm_calls)
    model = FakeModel(budget)
    stages = [
        plan,
        SearchStage(search, POLICY),
        PagesStage(Pages(), model, budget, POLICY),
        GatesStage(POLICY),
    ]
    return PeopleSearchPipeline(stages, llm_budget=budget), model


async def test_people_show_before_the_slow_searches_are_back():
    search = Search()
    plan = Plan(search)
    pipeline, model = _pipeline(search, plan)
    shown: list[list[str]] = []
    events: list[dict] = []

    async def on_partial(people):
        shown.append([p.name for p in people])
        # The searches in the plan's words end only once somebody is shown.
        search.release.set()

    async def on_progress(event):
        events.append(event)

    async with asyncio.timeout(LIMIT):
        state = await pipeline.run(brief(), on_partial=on_partial, on_progress=on_progress)

    assert len(plan.asked_before) == POLICY.max_early_searches
    assert shown[0] == ["Ayesha Khan", "Bilal Ahmed"]
    first = next(data for name, _, data in model.calls if name == "PagePeople")
    assert "PAGE 1 |" in first and "PAGE 2 |" not in first
    # The late searches still count, and their pages are read too.
    assert len(search.asked) == state.searches_done == state.pages_read == 4
    counts = [e["counts"] for e in events if "counts" in e]
    assert counts[-1] == {"searches": 4, "pages_read": 4}


async def test_a_vague_request_ends_without_waiting_for_its_early_searches():
    search = Search(stuck=True)
    pipeline, model = _pipeline(search, Plan(search, vague=True))

    async with asyncio.timeout(LIMIT):
        state = await pipeline.run(brief())

    assert state.needs_detail and state.people == [] and model.calls == []
    assert search.cancelled == len(search.asked) == POLICY.max_early_searches


def test_early_searches_use_the_users_own_words_and_place():
    assert early_queries(brief(), POLICY) == [
        f"{OWN_WORDS} Karachi",
        f"{OWN_WORDS} speakers Karachi",
    ]


def test_no_early_search_for_too_few_words_or_a_wider_round():
    assert early_queries(brief(who="interesting people"), POLICY) == []
    assert early_queries(brief(round=1, plan=PLAN), POLICY) == []


def test_a_long_request_keeps_its_place():
    queries = early_queries(brief(who="climate founders " * 11), POLICY)

    assert len(queries) == POLICY.max_early_searches
    assert all(q.endswith(" Karachi") and len(q) <= POLICY.max_term_chars for q in queries)
