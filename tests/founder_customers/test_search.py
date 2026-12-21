"""Customer search (founder journey): the staged pipeline, the job's claim
and outcome, and the HTTP contract."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
from pydantic import ValidationError

from app.core.settings import settings
from app.pipelines.founder_customers.api import service as customer_search_api
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.runner import NO_STAGES_NOTE, CustomerSearchPipeline
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.db import customer_search as search_db
from app.pipelines.founder_customers.jobs import find_customers as job
from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerSearchBrief,
    FoundCompetitor,
    FoundCustomer,
    Proof,
)
from tests.test_research_ownership import API, INTEL, as_, client, code, pool  # noqa: F401

BRIEF = {
    "product": {
        "name": "LabSprint",
        "website": None,
        "one_liner": "Short lessons plus hands-on labs in the browser.",
        "description": "A microlearning web app. Every lesson ends with a Docker lab.",
        "category": "Microlearning platform with hands-on tech labs",
        "features": ["Short lessons", "Browser labs"],
        "works_with": ["Docker"],
        "price": None,
        "kind": "software",
    },
    "customer_types": [
        {
            "id": "moving-to-containers",
            "kind": "company",
            "name": "Teams moving to containers",
            "description": "Companies adopting Docker whose teams need to learn it.",
            "signals": ["Job posts asking for Docker"],
            "buyer_titles": ["Head of Platform"],
        }
    ],
    "where": {"scope": "worldwide", "countries": [], "cities": []},
    "exclude": {"companies": [], "kinds": ["competitors"]},
}

PROOF = Proof(quote="Hands-on DevOps labs", url="https://kodekloud.com/")


def brief() -> CustomerSearchBrief:
    return CustomerSearchBrief.model_validate(BRIEF)


# --- brief -----------------------------------------------------------------------------


def test_an_email_anywhere_in_the_brief_is_refused():
    value = {**BRIEF, "product": {**BRIEF["product"], "description": "Write to jane@labs.io"}}

    with pytest.raises(ValidationError):
        CustomerSearchBrief.model_validate(value)


def test_unknown_fields_are_refused_so_nothing_extra_crosses():
    with pytest.raises(ValidationError):
        CustomerSearchBrief.model_validate({**BRIEF, "user_id": "u-1"})


# --- pipeline --------------------------------------------------------------------------


class AddsCompetitor:
    name = "competitors"

    async def run(self, state: SearchState) -> None:
        state.competitors.append(
            FoundCompetitor(
                name="KodeKloud", website="https://kodekloud.com/", about="DevOps courses with labs"
            )
        )


class SeesCompetitors:
    name = "customers"

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def run(self, state: SearchState) -> None:
        self.seen = [competitor.name for competitor in state.competitors]
        state.customers.append(
            FoundCustomer(
                kind="company",
                name="Acme",
                customer_type="moving-to-containers",
                why="Hiring for Docker",
                rank=1,
                proof=[PROOF],
            )
        )


async def test_stages_run_in_order_and_share_one_state():
    later = SeesCompetitors()

    state = await CustomerSearchPipeline([AddsCompetitor(), later]).run(brief())

    assert later.seen == ["KodeKloud"]
    assert [c.name for c in state.customers] == ["Acme"]
    assert [t["stage"] for t in state.timings] == ["competitors", "customers"]
    assert state.notes == []


async def test_with_no_stages_the_result_is_empty_and_says_why():
    state = await CustomerSearchPipeline([]).run(brief())

    assert state.competitors == [] and state.customers == []
    assert state.notes == [NO_STAGES_NOTE]


# --- job -------------------------------------------------------------------------------


@pytest.fixture
def sessions(db_session, monkeypatch):
    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr(job, "async_session_factory", factory)
    return db_session


async def _pending(db_session, request_id="s-1"):
    search, _ = await search_db.create_or_get_existing(
        db_session, caller_service="inroad-api", request_id=request_id, brief=BRIEF
    )
    return search


async def test_job_refuses_when_disabled(sessions, monkeypatch):
    monkeypatch.setattr(settings, "customer_search_enabled", False)
    search = await _pending(sessions)

    await job.find_customers({}, str(search.id))

    await sessions.refresh(search)
    assert (search.status, search.error_code) == ("failed", "search_disabled")


async def test_job_completes_with_the_pipelines_result(sessions, monkeypatch):
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(
        job,
        "_pipeline",
        lambda redis=None, search_id="": (CustomerSearchPipeline([AddsCompetitor()]), []),
    )
    search = await _pending(sessions)

    await job.find_customers({}, str(search.id))

    await sessions.refresh(search)
    assert search.status == "completed"
    assert [c["name"] for c in search.result["competitors"]] == ["KodeKloud"]
    assert search.result["timings"][0]["stage"] == "competitors"


async def test_a_duplicate_delivery_does_nothing(sessions, monkeypatch):
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    search = await _pending(sessions)
    await job.find_customers({}, str(search.id))
    await sessions.refresh(search)
    finished = search.completed_at

    await job.find_customers({}, str(search.id))

    await sessions.refresh(search)
    assert (search.attempt, search.completed_at) == (1, finished)


async def test_a_stage_past_the_deadline_fails_the_search(sessions, monkeypatch):
    class Slow:
        name = "slow"

        async def run(self, state: SearchState) -> None:
            await asyncio.sleep(5)

    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(
        job, "_pipeline", lambda redis=None, search_id="": (CustomerSearchPipeline([Slow()]), [])
    )
    monkeypatch.setattr(
        job, "DEFAULT_CUSTOMER_SEARCH_POLICY", CustomerSearchPolicy(deadline_seconds=0.05)
    )
    search = await _pending(sessions)

    await job.find_customers({}, str(search.id))

    await sessions.refresh(search)
    assert (search.status, search.error_code) == ("failed", "deadline_exceeded")


# --- HTTP ------------------------------------------------------------------------------


async def test_api_contract(pool, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(customer_search_api, "get_redis_pool", lambda: pool)
    body = {"request_id": "run-1", **BRIEF}
    async with client() as c:
        created = await c.post("/v1/customer-searches", json=body, headers=as_(API))
        again = await c.post("/v1/customer-searches", json=body, headers=as_(API))
        mine = await c.get(f"/v1/customer-searches/{created.json()['id']}", headers=as_(API))
        theirs = await c.get(f"/v1/customer-searches/{created.json()['id']}", headers=as_(INTEL))
        anonymous = await c.post("/v1/customer-searches", json=body)

    assert created.status_code == 202 and created.json()["status"] == "pending"
    assert again.json()["id"] == created.json()["id"]
    assert len(pool.jobs) == 1 and pool.jobs[0][0] == "find_customers"
    assert mine.status_code == 200 and mine.json()["competitors"] == []
    assert (theirs.status_code, code(theirs)) == (404, "customer_search_not_found")
    assert anonymous.status_code == 401


async def test_api_is_off_by_default(pool, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "customer_search_enabled", False)
    async with client() as c:
        response = await c.post(
            "/v1/customer-searches", json={"request_id": "run-2", **BRIEF}, headers=as_(API)
        )

    assert (response.status_code, code(response)) == (503, "customer_search_disabled")
