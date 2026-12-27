"""The find_people job, end to end with fakes: the HTTP brief, the job with
Olostep over a mock transport and a fake model, then the result read back.
Also the credit caps, the claim, and a vague "who" that spends nothing."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from pydantic import SecretStr

from app.core.settings import settings
from app.domain.llm import LLMCallBudget, LLMProviderError
from app.pipelines.people_search.api import service as people_api
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.db import people_search as search_db
from app.pipelines.people_search.jobs import find_people as job
from app.pipelines.people_search.schemas.plan import SearchPlan
from tests.people_helpers import TEST_KEY_V1, b64
from tests.people_search.fakes import PLAN, FakeModel, OlostepFake
from tests.test_research_ownership import API, as_, client, pool  # noqa: F401

pytestmark = pytest.mark.asyncio

BRIEF = {"who": "Product managers at fintech startups", "where": ["Karachi"]}


@pytest.fixture
def sessions(db_session, monkeypatch):
    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr(job, "async_session_factory", factory)
    monkeypatch.setattr(settings, "people_search_enabled", True)
    # Names are checked against removal requests; without keys none would pass.
    keys = SecretStr(f"1:active:{b64(TEST_KEY_V1)}")
    monkeypatch.setattr(settings, "people_suppression_keys", keys)
    return db_session


def use(monkeypatch, fake: OlostepFake, model_kwargs: dict | None = None) -> list[FakeModel]:
    models: list[FakeModel] = []

    def llm(budget: LLMCallBudget) -> FakeModel:
        models.append(FakeModel(budget, **(model_kwargs or {})))
        return models[-1]

    monkeypatch.setattr(job, "_olostep", lambda budget, redis: fake.client(budget))
    monkeypatch.setattr(job, "_llm", llm)
    return models


async def _pending(db, brief=None, request_id="run-1:0"):
    search, _ = await search_db.create_or_get_existing(
        db, caller_service="inroad-api", request_id=request_id, brief=brief or BRIEF
    )
    return search


async def test_end_to_end_brief_job_result(pool, sessions, monkeypatch):  # noqa: F811
    monkeypatch.setattr(people_api, "get_redis_pool", lambda: pool)
    fake = OlostepFake()
    use(monkeypatch, fake, {"find_pages": True})
    async with client() as c:
        created = await c.post(
            "/v1/people-searches", json={"request_id": "run-1:0", **BRIEF}, headers=as_(API)
        )
        assert created.status_code == 202
        [(name, (search_id,), _)] = pool.jobs
        assert name == "find_people"

        await job.find_people({}, search_id)

        read = await c.get(f"/v1/people-searches/{search_id}", headers=as_(API))
    body = read.json()
    assert body["status"] == "completed"
    assert [p["name"] for p in body["people"]] == ["Ayesha Khan", "Bilal Ahmed"]
    for person in body["people"]:
        source = person["sources"][0]
        assert source["url"] and person["name"] in source["quote"] and source["seen_at"]
    assert "Omar Siddiqui" not in read.text
    assert {c["domain"] for c in body["companies"]} == {"sadapay.pk", "nayapay.com", "abhi.com.pk"}
    assert body["plan"]["roles"] == ["Product Manager"]
    usage = body["usage"]
    assert usage["olostep_credits"] <= PeopleSearchPolicy().max_credits_round0
    # Two in the user's own words before the plan, then the plan's two.
    assert usage["olostep_searches"] == fake.count("searches") == 4
    assert usage["olostep_reads"] == fake.count("scrapes")
    # The plan, the first page alone, then the other page.
    assert usage["llm_calls"] == 3


async def test_the_plan_retries_on_its_own_budget(sessions, monkeypatch):
    fake = OlostepFake()
    models = use(monkeypatch, fake)
    search = await _pending(sessions)
    # The job builds the pages model first, then the plan model.
    real_llm = job._llm

    def llm(budget: LLMCallBudget) -> FakeModel:
        model = real_llm(budget)
        if len(models) == 2:
            model.error = LLMProviderError("down")
        return model

    monkeypatch.setattr(job, "_llm", llm)

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    pages_model, plan_model = models
    policy = PeopleSearchPolicy()
    assert plan_model.budget.max_calls == policy.plan_llm_attempts == 2
    assert [c[0] for c in plan_model.calls] == ["SearchPlan", "SearchPlan"]
    # Planning never takes from the page-reading calls.
    assert pages_model.budget.max_calls == policy.max_llm_calls
    assert all(c[0] == "PagePeople" for c in pages_model.calls)
    assert search.result["usage"]["llm_calls"] == 2 + len(pages_model.calls)


async def test_a_vague_who_spends_nothing(sessions, monkeypatch):
    fake = OlostepFake()
    use(monkeypatch, fake, {"plan": {"too_vague": True, "widen_prompts": ["What field?"]}})
    search = await _pending(sessions, {"who": "interesting people"})

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    assert search.status == "completed"
    assert search.result["needs_detail"] is True and search.result["people"] == []
    assert fake.requests == [] and search.result["usage"]["olostep_credits"] == 0


async def test_credits_never_pass_the_rounds_cap_even_with_retries(sessions, monkeypatch):
    fake = OlostepFake(status=500)
    use(monkeypatch, fake, {"plan": {**PLAN, "queries": [f"q{n}" for n in range(9)]}})
    search = await _pending(sessions)

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    policy = PeopleSearchPolicy()
    # Every search failed and was retried: the budget counted each request,
    # and the one past the budget was never sent.
    assert fake.count("searches") == policy.max_searches_round0
    assert search.result["usage"]["olostep_credits"] == 6 * 15
    assert search.result["usage"]["olostep_credits"] <= policy.max_credits_round0


async def test_many_results_stay_within_the_read_cap(sessions, monkeypatch):
    def many(query: str) -> list[dict]:
        return [{"url": f"https://lu.ma/{query}-{n}", "title": "speakers"} for n in range(20)]

    fake = OlostepFake(search=many, pages={})
    use(monkeypatch, fake)
    search = await _pending(sessions)

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    usage = search.result["usage"]
    assert fake.count("scrapes") <= PeopleSearchPolicy().max_reads_round0
    assert usage["olostep_credits"] <= PeopleSearchPolicy().max_credits_round0


async def test_a_wider_round_has_the_smaller_cap(sessions, monkeypatch):
    fake = OlostepFake(status=500)
    models = use(monkeypatch, fake)
    plan = SearchPlan.model_validate({**PLAN, "queries": [f"q{n}" for n in range(6)]})
    search = await _pending(sessions, {**BRIEF, "round": 1, "plan": plan.model_dump()}, "run-1:1")

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    assert fake.count("searches") == PeopleSearchPolicy().max_searches_round_n
    assert search.result["usage"]["olostep_credits"] <= PeopleSearchPolicy().max_credits_round_n
    assert all(name != "SearchPlan" for name, _, _ in models[0].calls)


async def test_the_job_refuses_when_disabled(sessions, monkeypatch):
    monkeypatch.setattr(settings, "people_search_enabled", False)
    search = await _pending(sessions)

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    assert (search.status, search.error_code) == ("failed", "search_disabled")


async def test_a_duplicate_delivery_does_nothing(sessions, monkeypatch):
    fake = OlostepFake()
    use(monkeypatch, fake)
    search = await _pending(sessions)
    await job.find_people({}, str(search.id))
    sent = len(fake.requests)

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    assert search.attempt == 1 and len(fake.requests) == sent


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def lrange(self, key, start, stop):
        return []

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value


async def test_a_running_search_shows_who_it_has_found_so_far(sessions, monkeypatch):
    from app.pipelines.people_search.core import partial
    from app.pipelines.people_search.schemas.search import FoundPerson, PersonSource

    redis = _Redis()
    monkeypatch.setattr(people_api, "get_redis_pool", lambda: redis)
    search = await _pending(sessions)
    await partial.write(
        redis,
        str(search.id),
        [
            FoundPerson(
                name="Ayesha Khan",
                title="Product Manager",
                sources=[PersonSource(url="https://lu.ma/x", kind="event", quote="Ayesha Khan")],
            )
        ],
    )
    from app.core.service_auth import ServiceCaller, ServiceScope

    caller = ServiceCaller(service="inroad-api", scope=ServiceScope.RESEARCH_READ)
    running = await people_api.get_search(sessions, caller=caller, search_id=search.id)
    assert [p.name for p in running.partial_people] == ["Ayesha Khan"]
    assert running.people == []


async def _out_of_time(monkeypatch, sessions, *, people):
    from app.pipelines.people_search.core.runner import PeopleSearchPipeline
    from app.pipelines.people_search.core.state import SearchState
    from app.pipelines.people_search.schemas.search import FoundPerson, PersonSource

    async def run(self, brief, **kwargs):
        assert kwargs["deadline_seconds"] == PeopleSearchPolicy().deadline_seconds
        source = PersonSource(url="https://lu.ma/x", kind="event", quote="Ayesha Khan")
        found = [FoundPerson(name="Ayesha Khan", title="PM", sources=[source])] if people else []
        return SearchState(brief=brief, people=found, out_of_time=True)

    use(monkeypatch, OlostepFake())
    monkeypatch.setattr(PeopleSearchPipeline, "run", run)
    search = await _pending(sessions)
    await job.find_people({}, str(search.id))
    await sessions.refresh(search)
    return search


async def test_the_time_limit_completes_with_the_people_found(sessions, monkeypatch):
    search = await _out_of_time(monkeypatch, sessions, people=True)
    assert search.status == "completed" and search.result["people"][0]["name"] == "Ayesha Khan"


async def test_the_time_limit_with_nobody_found_is_a_failure(sessions, monkeypatch):
    search = await _out_of_time(monkeypatch, sessions, people=False)
    assert search.status == "failed" and search.error_code == "deadline_exceeded"
