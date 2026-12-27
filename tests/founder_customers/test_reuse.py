"""Customer search: a repeat search for the same product reuses the plan and
the competitors of the latest completed one, so neither stage calls the
model or web search again. Only for the same caller, an unchanged product,
a finished search with a model plan and competitors, within the window."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import func, update
from sqlalchemy.exc import OperationalError

from app.core.settings import settings
from app.domain.llm import LLMCallBudget
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.reuse import (
    REUSED_COMPETITORS,
    REUSED_FROM,
    REUSED_PLAN,
)
from app.pipelines.founder_customers.core.runner import CustomerSearchPipeline
from app.pipelines.founder_customers.core.steps import default_stages
from app.pipelines.founder_customers.db import customer_search as search_db
from app.pipelines.founder_customers.jobs import find_customers as job
from app.pipelines.founder_customers.models.customer_search import CustomerSearch
from app.pipelines.founder_customers.schemas.competitors import CompetitorPicks
from app.pipelines.founder_customers.schemas.customer_search import CustomerSearchBrief
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.steps.competitors.stage import CompetitorStage
from app.pipelines.founder_customers.steps.plan.earlier import EarlierSearches
from app.pipelines.founder_customers.steps.plan.rules import check_plan
from app.pipelines.founder_customers.steps.plan.stage import PlanStage
from tests.founder_customers.test_competitors import (
    HITS,
    QUERIES,
    FakeOlostep,
    _Closable,
    _fetcher_of_plain_pages,
    web,
)
from tests.founder_customers.test_competitors import FakeModel as AnswerModel
from tests.founder_customers.test_plan import BRIEF, GOOD
from tests.web_helpers import use_web_client

POLICY = CustomerSearchPolicy()
PICKS = {
    "competitors": [
        {"result": 1, "name": "Killercoda", "about": "Interactive Docker scenarios."},
        {"result": 2, "name": "KodeKloud", "about": "DevOps courses with hands-on labs."},
    ]
}
COMPETITORS = [
    {"name": "Killercoda", "website": "https://killercoda.com", "about": "Docker scenarios."},
    {"name": "KodeKloud", "website": "https://kodekloud.com", "about": "DevOps courses."},
]


def brief(value: dict | None = None) -> CustomerSearchBrief:
    return CustomerSearchBrief.model_validate(value or BRIEF)


def model_plan(**changes) -> dict:
    plan = check_plan(SearchPlan.model_validate({**GOOD, **changes}), brief(), POLICY)
    return plan.model_dump(mode="json")


class CountingModel(AnswerModel):
    """Answers the plan and the competitor call; records which schemas it was asked for."""

    def __init__(self, schemas: list[type], budget: LLMCallBudget | None = None) -> None:
        super().__init__(GOOD)
        self.budget = budget
        self.schemas = schemas

    async def generate_structured(self, *, system_prompt, source_data, schema):
        if self.budget is not None:
            self.budget.reserve()
        self.schemas.append(schema)
        answers = {SearchPlan: GOOD, CompetitorPicks: PICKS}
        self.answer = answers.get(schema, {})
        return await super().generate_structured(
            system_prompt=system_prompt, source_data=source_data, schema=schema
        )


@pytest.fixture
def sessions(db_session, monkeypatch):
    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr(job, "async_session_factory", factory)
    return db_session


def factory_of(db):
    @asynccontextmanager
    async def factory():
        yield db

    return factory


async def _finished(
    db,
    request_id: str,
    *,
    value: dict | None = None,
    caller: str = "inroad-api",
    plan: dict | None = None,
    competitors: list | None = None,
    usage: dict | None = None,
) -> CustomerSearch:
    """An earlier search that completed with this plan and these competitors."""
    search, _ = await search_db.create_or_get_existing(
        db, caller_service=caller, request_id=request_id, brief=value or BRIEF
    )
    claim = await search_db.claim_search(
        db, search_id=search.id, ttl=timedelta(minutes=5), max_attempts=2
    )
    assert claim is not None
    result = {
        "competitors": COMPETITORS if competitors is None else competitors,
        "customers": [],
        "usage": usage or {},
    }
    await search_db.complete_search(
        db, claim=claim, result=result, plan=model_plan() if plan is None else plan
    )
    await db.refresh(search)
    return search


async def _current(db, request_id: str = "now", value: dict | None = None, caller="inroad-api"):
    search, _ = await search_db.create_or_get_existing(
        db, caller_service=caller, request_id=request_id, brief=value or BRIEF
    )
    return search


async def _find(db, current: CustomerSearch, value: dict | None = None):
    earlier = EarlierSearches(factory_of(db), current.id, POLICY)
    return await earlier.find(brief(value))


# --- the repeat search, end to end --------------------------------------------------------


class JobWorld:
    """The job with a fake model and fake Olostep, recording what each run asked."""

    def __init__(self, monkeypatch) -> None:
        self.schemas: list[type] = []
        self.queries: list[str] = []
        hits = {q: HITS[QUERIES[i % 2]] for i, q in enumerate(GOOD["competitor_queries"])}
        world = self

        class Recording(_Closable):
            async def search(self, query: str):
                world.queries.append(query)
                return await super().search(query)

        monkeypatch.setattr(settings, "customer_search_enabled", True)
        monkeypatch.setattr(settings, "olostep_api_key", SecretStr("fake"))
        monkeypatch.setattr(
            job, "_llm", lambda budget, **limits: CountingModel(self.schemas, budget)
        )
        use_web_client(monkeypatch, lambda **kwargs: Recording(hits, kwargs["budget"]))
        monkeypatch.setattr(job, "_github_fetcher", lambda: None)
        monkeypatch.setattr(job, "SafeFetcher", _fetcher_of_plain_pages)

    async def run(self, db, request_id: str, value: dict | None = None):
        self.schemas.clear()
        self.queries.clear()
        search = await _current(db, request_id, value)
        await job.find_customers({}, str(search.id))
        await db.refresh(search)
        return search


async def test_a_repeat_search_does_not_plan_or_search_competitors_again(sessions, monkeypatch):
    world = JobWorld(monkeypatch)
    first = await world.run(sessions, "repeat-1")
    assert SearchPlan in world.schemas and CompetitorPicks in world.schemas
    assert set(GOOD["competitor_queries"]) <= set(world.queries)

    second = await world.run(sessions, "repeat-2")

    assert second.status == "completed"
    assert SearchPlan not in world.schemas and CompetitorPicks not in world.schemas
    assert not set(GOOD["competitor_queries"]) & set(world.queries)
    assert second.plan == first.plan
    assert second.result["competitors"] == first.result["competitors"]
    usage = second.result["usage"]
    assert usage[REUSED_FROM] == str(first.id)
    assert usage[REUSED_PLAN] is True and usage[REUSED_COMPETITORS] is True
    assert [t["stage"] for t in second.result["timings"]][:2] == ["plan", "competitors"]


async def test_a_search_that_reused_is_never_the_source_so_the_window_counts_from_the_first(
    sessions, monkeypatch
):
    world = JobWorld(monkeypatch)
    first = await world.run(sessions, "chain-1")
    await world.run(sessions, "chain-2")

    third = await world.run(sessions, "chain-3")

    assert third.result["usage"][REUSED_FROM] == str(first.id)


async def test_customers_already_found_and_excludes_do_not_stop_reuse(sessions, monkeypatch):
    world = JobWorld(monkeypatch)
    first = await world.run(sessions, "found-1")
    later = {
        **BRIEF,
        "exclude": {"companies": ["Udemy", "Coursera"], "kinds": ["competitors"]},
        "already_found": {"websites": ["https://acme.example"], "names": ["Acme"]},
    }

    second = await world.run(sessions, "found-2", later)

    assert second.result["usage"][REUSED_FROM] == str(first.id)


async def test_an_edited_product_is_planned_and_searched_again(sessions, monkeypatch):
    world = JobWorld(monkeypatch)
    await world.run(sessions, "edit-1")
    edited = {**BRIEF, "product": {**BRIEF["product"], "description": "Now with Kubernetes labs."}}

    second = await world.run(sessions, "edit-2", edited)

    assert SearchPlan in world.schemas and CompetitorPicks in world.schemas
    assert REUSED_FROM not in second.result["usage"]


# --- the stages, with an earlier search in the database ----------------------------------


async def test_a_reused_plan_and_competitors_still_report_progress_and_timings(db_session):
    earlier = await _finished(db_session, "before")
    current = await _current(db_session)
    schemas: list[type] = []
    olostep = FakeOlostep(HITS)
    reuse = EarlierSearches(factory_of(db_session), current.id, POLICY)
    model = CountingModel(schemas)
    stages = [
        PlanStage(model, POLICY, reuse),
        CompetitorStage(web(olostep), model, POLICY, reuse),
    ]
    events: list[dict] = []

    async def record(event: dict) -> None:
        events.append(event)

    state = await CustomerSearchPipeline(stages).run(brief(), on_progress=record)

    assert schemas == [] and olostep.queries == []
    assert state.plan is not None and state.plan.model_dump(mode="json") == earlier.plan
    assert [c.name for c in state.competitors] == ["Killercoda", "KodeKloud"]
    assert state.usage[REUSED_FROM] == str(earlier.id)
    assert [(e["stage"], e["state"]) for e in events] == [
        ("plan", "started"),
        ("plan", "done"),
        ("competitors", "started"),
        ("competitors", "done"),
    ]
    assert events[-1]["detail"].startswith("2 competitors found")
    assert [t["stage"] for t in state.timings] == ["plan", "competitors"]


async def test_the_same_product_is_found(db_session):
    earlier = await _finished(db_session, "before")
    current = await _current(db_session)

    found = await _find(db_session, current)

    assert found is not None and found.search_id == str(earlier.id)


async def test_the_latest_of_several_is_reused(db_session):
    await _finished(db_session, "older")
    newer = await _finished(db_session, "newer")
    current = await _current(db_session)

    found = await _find(db_session, current)

    assert found is not None and found.search_id == str(newer.id)


async def test_a_changed_customer_type_or_place_is_not_the_same_product(db_session):
    await _finished(db_session, "before")
    types = [{**BRIEF["customer_types"][0], "signals": ["Hiring DevOps engineers"]}]
    current = await _current(db_session)

    assert await _find(db_session, current, {**BRIEF, "customer_types": types}) is None
    where = {"scope": "countries", "countries": ["PK"], "cities": []}
    assert await _find(db_session, current, {**BRIEF, "where": where}) is None


async def test_another_callers_search_is_never_reused(db_session):
    await _finished(db_session, "before", caller="inroad-other")
    current = await _current(db_session)

    assert await _find(db_session, current) is None


async def test_a_search_older_than_the_window_is_not_reused(db_session):
    earlier = await _finished(db_session, "before")
    await db_session.execute(
        update(CustomerSearch)
        .where(CustomerSearch.id == earlier.id)
        .values(
            completed_at=func.clock_timestamp() - timedelta(days=POLICY.reuse_plan_days, hours=1)
        )
    )
    current = await _current(db_session)

    assert await _find(db_session, current) is None


async def test_a_failed_earlier_search_is_not_reused(db_session):
    earlier = await _finished(db_session, "before")
    await db_session.execute(
        update(CustomerSearch)
        .where(CustomerSearch.id == earlier.id)
        .values(status="failed", error_code="deadline_exceeded", error_message="x")
    )
    current = await _current(db_session)

    assert await _find(db_session, current) is None


async def test_a_search_still_running_is_not_reused(db_session):
    running = await _current(db_session, "running")
    await search_db.claim_search(
        db_session, search_id=running.id, ttl=timedelta(minutes=5), max_attempts=2
    )
    current = await _current(db_session)

    assert await _find(db_session, current) is None


@pytest.mark.parametrize(
    "stored",
    [
        {"competitors": []},
        {"plan": {**model_plan(), "source": "fallback"}},
        {"plan": {"competitor_queries": "not a list"}},
        {"competitors": [{"name": "LabSprint", "website": "https://x.example", "about": "us"}]},
        {"usage": {REUSED_FROM: "an-earlier-id"}},
    ],
    ids=["no-competitors", "fallback-plan", "unreadable-plan", "only-itself", "itself-reused"],
)
async def test_an_earlier_search_with_nothing_worth_reusing_is_not_reused(db_session, stored):
    await _finished(db_session, "before", **stored)
    current = await _current(db_session)

    assert await _find(db_session, current) is None


async def test_an_empty_earlier_search_does_not_hide_an_older_good_one(db_session):
    good = await _finished(db_session, "good")
    await _finished(db_session, "empty", competitors=[])
    current = await _current(db_session)

    found = await _find(db_session, current)

    assert found is not None and found.search_id == str(good.id)


async def test_a_reused_plan_passes_todays_rules_again(db_session):
    # Written before the rule that drops jobs nearly every company has.
    old = model_plan()
    old["customer_types"][0]["hiring_roles"] = ["Software Engineer", "Platform Engineer"]
    await _finished(db_session, "before", plan=old)
    current = await _current(db_session)
    reuse = EarlierSearches(factory_of(db_session), current.id, POLICY)
    state_plan = PlanStage(None, POLICY, reuse)
    pipeline = CustomerSearchPipeline([state_plan])

    state = await pipeline.run(brief())

    assert state.plan is not None
    assert state.plan.customer_types[0].hiring_roles == ["Platform Engineer"]


async def test_a_database_error_means_no_reuse_and_the_stages_run(db_session):
    @asynccontextmanager
    async def broken():
        raise OperationalError("select", {}, Exception("down"))
        yield db_session

    current = await _current(db_session)
    schemas: list[type] = []
    reuse = EarlierSearches(broken, current.id, POLICY)
    model = CountingModel(schemas)

    state = await CustomerSearchPipeline([PlanStage(model, POLICY, reuse)]).run(brief())

    assert schemas == [SearchPlan]
    assert REUSED_FROM not in state.usage


async def test_without_reuse_the_stages_are_unchanged():
    schemas: list[type] = []
    olostep = FakeOlostep({q: HITS[QUERIES[0]] for q in GOOD["competitor_queries"]})
    model = CountingModel(schemas)
    stages = [PlanStage(model, POLICY), CompetitorStage(web(olostep), model, POLICY)]

    state = await CustomerSearchPipeline(stages).run(brief())

    assert schemas == [SearchPlan, CompetitorPicks]
    assert REUSED_FROM not in state.usage


async def test_default_stages_hand_reuse_to_the_plan_and_competitor_stages(db_session):
    earlier = await _finished(db_session, "before")
    current = await _current(db_session)
    reuse = EarlierSearches(factory_of(db_session), current.id, POLICY)
    stages = default_stages(llm=None, search=None, policy=POLICY, reuse=reuse)[:2]

    state = await CustomerSearchPipeline(stages).run(brief())

    assert state.usage[REUSED_FROM] == str(earlier.id)
    assert state.usage[REUSED_COMPETITORS] is True
