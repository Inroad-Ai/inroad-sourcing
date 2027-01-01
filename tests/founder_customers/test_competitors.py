"""Customer search, stage 2: competitors by name. Web search results, the
rules that pick which sites may be a competitor, the model's picks, and what
the job stores. No competitor page is ever read."""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
import pytest

from app.core.settings import settings
from app.domain.llm import LLMCallBudget, LLMRateLimitError, LLMStructuredResult
from app.domain.olostep import OlostepCallBudget, OlostepUnavailable, SearchHit
from app.net.fetcher import SafeFetcher
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.core.steps import default_stages
from app.pipelines.founder_customers.db import customer_search as search_db
from app.pipelines.founder_customers.jobs import find_customers as job
from app.pipelines.founder_customers.schemas.customer_search import CustomerSearchBrief
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.competitors.results import rank_sites
from app.pipelines.founder_customers.steps.competitors.stage import (
    MODEL_FAILED_NOTE,
    NO_WEB_SEARCH_NOTE,
    SEARCH_DOWN_NOTE,
    CompetitorStage,
)
from tests.founder_customers.test_plan import BRIEF, GOOD
from tests.mock_transport import StreamingMockTransport, streaming_response
from tests.web_helpers import use_web_client

POLICY = CustomerSearchPolicy()
QUERIES = ["online hands-on Docker labs", "browser Docker practice"]

HITS = {
    QUERIES[0]: [
        SearchHit(
            "https://kodekloud.com/", "KodeKloud - DevOps courses with labs", "Hands-on labs"
        ),
        SearchHit("https://www.reddit.com/r/docker/1", "Best place to practice Docker?", "..."),
        SearchHit("https://medium.com/@x/top-10", "Top 10 Docker learning platforms", "..."),
        SearchHit("https://killercoda.com/", "Killercoda", "Interactive scenarios in your browser"),
    ],
    QUERIES[1]: [
        SearchHit("https://killercoda.com/playgrounds", "Killercoda playgrounds", "Docker"),
        SearchHit("https://labsprint.example/", "LabSprint", "Our own site"),
        SearchHit("https://www.g2.com/categories/x", "Best DevOps training", "..."),
    ],
}


class FakeOlostep:
    def __init__(self, hits: dict[str, list[SearchHit]], fail: bool = False) -> None:
        self.hits = hits
        self.fail = fail
        self.queries: list[str] = []

    async def search(self, query: str) -> list[SearchHit]:
        self.queries.append(query)
        if self.fail:
            raise OlostepUnavailable("down")
        return self.hits.get(query, [])


class MemoryCache:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ttl_seconds):
        self.values[key] = value


class FakeModel:
    def __init__(self, answer: dict | Exception) -> None:
        self.answer = answer
        self.sent: list[str] = []

    async def generate_structured(self, *, system_prompt, source_data, schema):
        self.sent.append(source_data)
        if isinstance(self.answer, Exception):
            raise self.answer
        return LLMStructuredResult(
            value=schema.model_validate(self.answer),
            provider="fake",
            model="fake",
            input_tokens=1,
            output_tokens=1,
            latency_ms=1,
        )


PICKS = {
    "competitors": [
        {
            "result": 1,
            "name": "Killercoda",
            "about": "Interactive Docker scenarios in the browser.",
        },
        {"result": 2, "name": "KodeKloud", "about": "DevOps courses with hands-on labs."},
    ]
}


def brief() -> CustomerSearchBrief:
    return CustomerSearchBrief.model_validate(
        {**BRIEF, "product": {**BRIEF["product"], "website": "https://labsprint.example"}}
    )


def web(olostep: FakeOlostep, cache: MemoryCache | None = None) -> WebSearch:
    return WebSearch(olostep, OlostepCallBudget(POLICY.max_olostep_calls), cache)


async def run_stage(search: WebSearch | None, model: FakeModel | None) -> SearchState:
    state = SearchState(brief=brief(), plan=SearchPlan(competitor_queries=QUERIES))
    await CompetitorStage(search, model, POLICY).run(state)
    return state


# --- which results can be a competitor ----------------------------------------------------


def test_one_entry_per_website_ranked_by_how_many_searches_found_it():
    sites = rank_sites(HITS.values(), own_domain="labsprint.example", limit=20)

    assert [s.domain for s in sites] == ["killercoda.com", "kodekloud.com"]
    assert sites[0].found_by == 2


def test_social_forums_blogs_review_sites_and_the_founders_own_site_are_never_offered():
    sites = rank_sites(HITS.values(), own_domain="labsprint.example", limit=20)

    domains = {s.domain for s in sites}
    assert not domains & {"reddit.com", "medium.com", "g2.com", "labsprint.example"}


def test_twenty_long_results_fit_the_models_input_limit():
    import json

    from app.pipelines.founder_customers.schemas.competitors import CompetitorPicks
    from app.pipelines.founder_customers.steps.competitors import prompt as competitor_prompt

    hits = [[SearchHit(f"https://site{i}.com/", "T" * 400, "S" * 2000) for i in range(30)]]
    sites = rank_sites(hits, own_domain=None, limit=POLICY.max_competitor_sites)
    system = competitor_prompt.system_prompt(POLICY) + json.dumps(
        CompetitorPicks.model_json_schema()
    )
    user = competitor_prompt.source_data(brief(), sites, POLICY)

    # The provider counts bytes as tokens and adds its own overhead.
    assert len(system.encode()) + len(user.encode()) < settings.llm_max_input_tokens - 1000


# --- the stage ----------------------------------------------------------------------------


async def test_competitors_are_named_with_the_results_own_website():
    model = FakeModel(PICKS)
    state = await run_stage(web(FakeOlostep(HITS)), model)

    # Result 1 is killercoda.com: found by both searches, so ranked first.
    assert [(c.name, c.website) for c in state.competitors] == [
        ("Killercoda", "https://killercoda.com"),
        ("KodeKloud", "https://kodekloud.com"),
    ]
    assert state.notes == []


async def test_the_model_sees_only_titles_and_snippets_never_a_page():
    model = FakeModel(PICKS)
    await run_stage(web(FakeOlostep(HITS)), model)

    [sent] = model.sent
    assert "RESULT 1 | killercoda.com" in sent
    assert "reddit" not in sent and "LabSprint" not in sent


async def test_a_pick_the_results_dont_have_is_dropped():
    model = FakeModel(
        {
            "competitors": [
                {"result": 9, "name": "Invented", "about": "Not in the results."},
                {"result": 1, "name": "Killercoda", "about": "Browser labs."},
                {"result": 1, "name": "Killercoda again", "about": "Same site twice."},
                {"result": 2, "name": "labsprint", "about": "Named like the founder's product."},
            ]
        }
    )
    state = await run_stage(web(FakeOlostep(HITS)), model)

    assert [c.name for c in state.competitors] == ["Killercoda"]


async def test_at_most_the_policys_number_of_competitors_are_kept():
    hits = {QUERIES[0]: [SearchHit(f"https://p{i}.com/", f"P{i}", "x") for i in range(15)]}
    picks = {"competitors": [{"result": i, "name": f"P{i}", "about": "x"} for i in range(1, 16)]}
    state = await run_stage(web(FakeOlostep(hits)), FakeModel(picks))

    assert len(state.competitors) == POLICY.max_competitors


async def test_without_web_search_the_stage_says_so():
    state = await run_stage(None, FakeModel(PICKS))

    assert state.competitors == [] and state.notes == [NO_WEB_SEARCH_NOTE]


async def test_failed_searches_give_no_competitors_and_never_fail_the_search():
    search = web(FakeOlostep(HITS, fail=True))
    state = await run_stage(search, FakeModel(PICKS))

    assert state.notes == [SEARCH_DOWN_NOTE]
    assert search.usage()["web_search_failures"] == 2


async def test_when_the_model_fails_no_competitors_are_guessed():
    state = await run_stage(web(FakeOlostep(HITS)), FakeModel(LLMRateLimitError("slow")))

    assert state.competitors == [] and state.notes == [MODEL_FAILED_NOTE]


async def test_a_repeated_search_is_answered_from_the_cache():
    olostep, cache = FakeOlostep(HITS), MemoryCache()
    await run_stage(web(olostep, cache), FakeModel(PICKS))
    second = web(olostep, cache)

    await run_stage(second, FakeModel(PICKS))

    assert len(olostep.queries) == 2
    assert second.usage()["web_search_cache_hits"] == 2
    assert second.usage()["olostep_credits"] == 0


# --- the job ------------------------------------------------------------------------------


@pytest.fixture
def sessions(db_session, monkeypatch):
    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr(job, "async_session_factory", factory)
    return db_session


class PlanThenPicks(FakeModel):
    """The plan call first, then the competitor call."""

    def __init__(self, budget: LLMCallBudget) -> None:
        super().__init__(GOOD)
        self.budget = budget

    async def generate_structured(self, *, system_prompt, source_data, schema):
        self.budget.reserve()
        self.answer = GOOD if schema is SearchPlan else PICKS
        return await super().generate_structured(
            system_prompt=system_prompt, source_data=source_data, schema=schema
        )


async def test_the_job_stores_competitors_and_counts_olostep(sessions, monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", SecretStr("fake"))
    monkeypatch.setattr(job, "_llm", lambda budget, **limits: PlanThenPicks(budget))
    hits = {query: HITS[QUERIES[i % 2]] for i, query in enumerate(GOOD["competitor_queries"])}
    use_web_client(monkeypatch, lambda **kwargs: _Closable(hits, kwargs["budget"]))
    monkeypatch.setattr(job, "_github_fetcher", lambda: None)
    monkeypatch.setattr(job, "SafeFetcher", _fetcher_of_plain_pages)
    search, _ = await search_db.create_or_get_existing(
        sessions, caller_service="inroad-api", request_id="comp-1", brief=BRIEF
    )

    await job.find_customers({}, str(search.id))

    await sessions.refresh(search)
    assert search.status == "completed"
    assert {c["name"] for c in search.result["competitors"]} == {"KodeKloud", "Killercoda"}
    # 4 searches (2 for competitors, 1 for companies, 1 for communities) at
    # 15 credits. Each competitor's home page is read by our own fetcher and
    # has no customers link, so Olostep reads it once to fill the gap (1
    # credit) and then searches for the customers page (15). Each competitor
    # also gets one funding news search for its investors (15). The map of local
    # places is off, so the place type is looked for on the web (15).
    assert search.result["usage"]["olostep_credits"] == 4 * 15 + 2 * 1 + 2 * 15 + 2 * 15 + 15
    assert search.result["usage"]["llm_calls"] == 2
    # The three kinds and the investors run together, so they finish in any order.
    timed = [t["stage"] for t in search.result["timings"]]
    assert timed[:2] == ["plan", "competitors"]
    assert sorted(timed[2:-3]) == ["companies", "customers", "groups", "investors", "places"]
    assert timed[-3:] == ["one_list", "research", "contacts"]


def _fetcher_of_plain_pages(policy, **kwargs):
    """Our own fetcher with no network: every site answers with a page that has
    no links, and no robots.txt."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(404, content=b"", headers={"content-type": "text/plain"})
        return streaming_response(
            200, content=b"<html><body>Home</body></html>", headers={"content-type": "text/html"}
        )

    return SafeFetcher(policy, transport=StreamingMockTransport(handle))


class _Closable(FakeOlostep):
    def __init__(self, hits, budget: OlostepCallBudget) -> None:
        super().__init__(hits)
        self.budget = budget

    async def search(self, query: str) -> list[SearchHit]:
        self.budget.reserve()
        return await super().search(query)

    async def scrape(self, url: str) -> str:
        self.budget.reserve()
        return "# Home\n[About](/about)"

    async def aclose(self) -> None:
        return None


def test_the_competitor_stage_runs_after_the_plan():
    stages = default_stages(llm=None, search=None, policy=POLICY)

    assert [stage.name for stage in stages] == [
        "plan",
        "competitors",
        "customers",
        "one_list",
        "research",
        "contacts",
    ]
