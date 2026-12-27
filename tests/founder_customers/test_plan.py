"""Customer search, stage 1: the search plan. The model's answer, the rules
that check it, the fallback when the model is unavailable, and what the job
stores."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

import pytest

from app.core.settings import settings
from app.domain.llm import LLMCallBudget, LLMRateLimitError, LLMStructuredResult
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.runner import CustomerSearchPipeline
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.core.steps import default_stages
from app.pipelines.founder_customers.db import customer_search as search_db
from app.pipelines.founder_customers.jobs import find_customers as job
from app.pipelines.founder_customers.schemas.customer_search import CustomerSearchBrief
from app.pipelines.founder_customers.schemas.plan import SearchPlan, TypePlan
from app.pipelines.founder_customers.shared.text import clean_terms
from app.pipelines.founder_customers.steps.plan.prompt import source_data, system_prompt
from app.pipelines.founder_customers.steps.plan.rules import NO_PLACE_CATEGORY_NOTE, buyers_by_type
from app.pipelines.founder_customers.steps.plan.stage import FALLBACK_NOTE, PlanStage

POLICY = CustomerSearchPolicy()

BRIEF = {
    "product": {
        "name": "LabSprint",
        "website": None,
        "one_liner": "Short lessons plus hands-on labs in the browser.",
        "description": "A microlearning web app. Every lesson ends with a Docker lab.",
        "category": "Microlearning platform with hands-on tech labs",
        "features": ["Short lessons", "Browser labs"],
        "works_with": ["Docker", "Kubernetes"],
        "price": "$20 per learner per month",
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
        },
        {
            "id": "devops-communities",
            "kind": "community",
            "name": "DevOps communities",
            "description": "Groups where people learn Docker.",
            "signals": ["Active Docker meetup"],
            "buyer_titles": ["Organizer"],
        },
        {
            "id": "training-centers",
            "kind": "place",
            "name": "IT training centers",
            "description": "Places that run Docker courses.",
            "signals": ["Runs DevOps courses"],
            "buyer_titles": ["Director"],
        },
    ],
    "where": {"scope": "cities", "countries": ["PK"], "cities": ["Lahore"]},
    "exclude": {"companies": ["Udemy"], "kinds": ["competitors"]},
}

GOOD = {
    "competitor_queries": ["hands-on Docker labs platform", "interactive DevOps training"],
    "customer_types": [
        {
            "id": "moving-to-containers",
            "need_phrases": ["migrate to Kubernetes", "containerize our services"],
            "company_words": ["SaaS"],
            "hiring_roles": ["Platform Engineer"],
            "tech_terms": ["kubernetes", "docker"],
            "web_queries": ["companies migrating to Kubernetes"],
        },
        {"id": "devops-communities", "web_queries": ["Docker meetup Lahore"]},
        {"id": "training-centers", "place_categories": ["vocational_and_technical_school"]},
    ],
}


def brief(**changes) -> CustomerSearchBrief:
    return CustomerSearchBrief.model_validate({**BRIEF, **changes})


class FakeModel:
    """Answers with a fixed plan, or raises; records what it was sent."""

    def __init__(self, answer: dict | Exception, budget: LLMCallBudget | None = None) -> None:
        self.answer = answer
        self.budget = budget
        self.calls: list[dict[str, str]] = []

    async def generate_structured(self, *, system_prompt, source_data, schema):
        if self.budget is not None:
            self.budget.reserve()
        self.calls.append({"system_prompt": system_prompt, "source_data": source_data})
        if isinstance(self.answer, Exception):
            raise self.answer
        return LLMStructuredResult(
            value=schema.model_validate(self.answer),
            provider="fake",
            model="fake",
            input_tokens=10,
            output_tokens=20,
            latency_ms=1,
        )


async def plan_for(answer: dict | Exception, value: CustomerSearchBrief | None = None):
    state = SearchState(brief=value or brief())
    await PlanStage(FakeModel(answer), POLICY).run(state)
    return state


def entry(plan: SearchPlan, type_id: str):
    return next(e for e in plan.customer_types if e.id == type_id)


# --- the model's plan -------------------------------------------------------------------


async def test_a_good_plan_is_kept_as_the_model_wrote_it():
    state = await plan_for(GOOD)

    assert state.plan.source == "model"
    assert state.plan.competitor_queries == GOOD["competitor_queries"]
    company = entry(state.plan, "moving-to-containers")
    assert company.need_phrases == ["migrate to Kubernetes", "containerize our services"]
    assert company.company_words == ["SaaS"]
    assert company.hiring_roles == ["Platform Engineer"]
    assert company.tech_terms == ["kubernetes"]
    assert company.web_queries == ["companies migrating to Kubernetes"]
    assert entry(state.plan, "devops-communities").web_queries == ["Docker meetup Lahore"]
    assert entry(state.plan, "training-centers").place_categories == [
        "vocational_and_technical_school"
    ]
    assert state.notes == []


async def test_each_kind_keeps_only_the_field_it_is_searched_by():
    answer = {
        **GOOD,
        "customer_types": [
            {
                "id": "moving-to-containers",
                "need_phrases": ["adopt Docker now"],
                "place_categories": ["corporate_or_business_office"],
            },
            {
                "id": "devops-communities",
                "web_queries": ["Docker meetup"],
                "need_phrases": ["learn Docker fast"],
                "hiring_roles": ["y"],
            },
            {"id": "training-centers", "place_categories": ["school"], "web_queries": ["z"]},
        ],
    }
    state = await plan_for(answer)

    company, community, place = state.plan.customer_types
    assert company.place_categories == []
    assert (community.need_phrases, community.hiring_roles) == ([], [])
    assert place.web_queries == []


async def test_a_made_up_place_category_is_dropped():
    answer = {
        **GOOD,
        "customer_types": [
            *GOOD["customer_types"][:2],
            {"id": "training-centers", "place_categories": ["Coding_Bootcamp", "SCHOOL"]},
        ],
    }
    state = await plan_for(answer)

    assert entry(state.plan, "training-centers").place_categories == ["school"]


async def test_a_place_type_with_no_real_category_says_so():
    answer = {
        **GOOD,
        "customer_types": [
            *GOOD["customer_types"][:2],
            {"id": "training-centers", "place_categories": ["coding_bootcamp"]},
        ],
    }
    state = await plan_for(answer)

    assert entry(state.plan, "training-centers").place_categories == []
    assert state.notes == [NO_PLACE_CATEGORY_NOTE.format(name="IT training centers")]


async def test_limits_cut_long_lists_and_repeats_count_once():
    answer = {
        **GOOD,
        "competitor_queries": ["a", "A", "b", "c", "d", "e", "f"],
        "customer_types": [
            {"id": "moving-to-containers", "need_phrases": [f"need {i}" for i in range(12)]},
            *GOOD["customer_types"][1:],
        ],
    }
    state = await plan_for(answer)

    assert state.plan.competitor_queries == ["a", "b", "c", "d"]
    assert len(entry(state.plan, "moving-to-containers").need_phrases) == POLICY.max_need_phrases


async def test_emails_links_and_overlong_terms_never_reach_a_search():
    assert clean_terms(
        ["jane@labs.io meetup", "https://meetup.com/docker", "www.example.com", "x" * 81, "ok"],
        limit=10,
        max_chars=80,
    ) == ["ok"]


async def test_a_type_the_model_left_out_is_planned_from_the_founders_words():
    answer = {**GOOD, "customer_types": [GOOD["customer_types"][1], {"id": "invented"}]}
    state = await plan_for(answer)

    assert [e.id for e in state.plan.customer_types] == [
        "moving-to-containers",
        "devops-communities",
        "training-centers",
    ]
    assert entry(state.plan, "moving-to-containers").need_phrases == ["Job posts asking for Docker"]


async def test_a_single_word_is_never_a_need_phrase():
    answer = {
        **GOOD,
        "customer_types": [
            {
                "id": "moving-to-containers",
                "need_phrases": ["Docker", "training", "migrate to Kubernetes"],
            },
            *GOOD["customer_types"][1:],
        ],
    }
    state = await plan_for(answer)

    assert entry(state.plan, "moving-to-containers").need_phrases == ["migrate to Kubernetes"]


async def test_a_company_with_only_score_words_is_planned_from_the_founders_words():
    answer = {
        **GOOD,
        "customer_types": [
            {"id": "moving-to-containers", "company_words": ["SaaS"], "tech_terms": ["docker"]},
            *GOOD["customer_types"][1:],
        ],
    }
    state = await plan_for(answer)

    company = entry(state.plan, "moving-to-containers")
    assert company.need_phrases == ["Job posts asking for Docker"]
    assert company.tech_terms == ["Kubernetes"]


# --- fallback ---------------------------------------------------------------------------


async def test_when_the_model_fails_the_plan_comes_from_the_founders_words():
    state = await plan_for(LLMRateLimitError("slow down"))

    assert state.plan.source == "fallback"
    assert state.plan.competitor_queries[0] == "Microlearning platform with hands-on tech labs"
    company = entry(state.plan, "moving-to-containers")
    assert company.need_phrases == ["Job posts asking for Docker"]
    assert company.tech_terms == ["Kubernetes"]
    assert company.web_queries == ["Teams moving to containers Lahore"]
    assert company.hiring_roles == []
    assert entry(state.plan, "devops-communities").web_queries[0] == "DevOps communities Lahore"
    assert FALLBACK_NOTE in state.notes
    assert NO_PLACE_CATEGORY_NOTE.format(name="IT training centers") in state.notes


async def test_with_no_model_configured_the_search_still_gets_a_plan():
    state = SearchState(brief=brief())
    await PlanStage(None, POLICY).run(state)

    assert state.plan.source == "fallback"


# --- what the model is sent ---------------------------------------------------------------


def test_the_model_gets_search_material_only():
    sent = json.loads(source_data(brief()))

    assert "LabSprint" not in json.dumps(sent)
    assert "price" not in sent["product"] and "exclude" not in sent
    assert "buyer_titles" not in sent["customer_types"][0]
    assert "vocational_and_technical_school" in sent["place_categories_allowed"]


def test_place_categories_are_sent_only_when_a_type_can_use_them():
    groups_only = brief(customer_types=BRIEF["customer_types"][1:2])

    assert "place_categories_allowed" not in json.loads(source_data(groups_only))


# --- companies of a trade ---------------------------------------------------------------

LAW_FIRMS = {
    "id": "law-firms",
    "kind": "company",
    "name": "Law firms",
    "description": "Small law firms.",
    "signals": ["Handles many cases"],
}
TRADE = {
    "searches": [{"name": "places", "use": False}, {"name": "job_boards", "use": True}],
    "cities": ["London", "Manchester", "Leeds"],
    "customer_types": [
        {
            "id": "law-firms",
            "place_categories": ["attorney_or_law_firm", "corporate_or_business_office"],
            "need_phrases": ["manage legal cases"],
            "hiring_roles": ["Paralegal"],
            "tech_terms": ["clio"],
            "web_queries": ["family law firm Manchester"],
        }
    ],
}
IN_GB = {"scope": "countries", "countries": ["GB"]}


async def test_a_company_of_a_trade_is_looked_for_on_the_map_not_on_job_boards():
    state = await plan_for(TRADE, brief(customer_types=[LAW_FIRMS], where=IN_GB))

    (firms,) = state.plan.customer_types
    assert firms.place_categories == ["attorney_or_law_firm"]
    assert firms.web_queries == ["family law firm Manchester"]
    assert (firms.need_phrases, firms.hiring_roles, firms.tech_terms) == ([], [], [])
    assert state.plan.is_on("places")  # even when the model turned it off
    assert not state.plan.is_on("job_boards")


async def test_the_plans_cities_are_used_only_when_the_founder_named_none():
    async def cities(where: dict, answer: dict = TRADE) -> list[str]:
        value = brief(customer_types=[LAW_FIRMS], where=where)
        return (await plan_for(answer, value)).plan.cities

    assert await cities(IN_GB) == ["London", "Manchester"]
    assert await cities({**IN_GB, "scope": "cities", "cities": ["Bath"]}) == []
    assert await cities({"scope": "worldwide"}) == []
    no_trade = {**TRADE, "customer_types": [{"id": "law-firms", "need_phrases": ["win cases"]}]}
    assert await cities(IN_GB, no_trade) == []


def test_the_instructions_carry_no_founder_text():
    prompt = system_prompt(POLICY)

    assert "Docker" not in prompt and "Lahore" not in prompt


def test_the_instructions_ask_for_every_company_list():
    prompt = system_prompt(POLICY)

    for field in ("need_phrases", "company_words", "hiring_roles", "tech_terms", "web_queries"):
        assert f'"{field}"' in prompt


def test_company_searches_are_for_a_need_that_is_still_open():
    prompt = system_prompt(POLICY)

    assert "STILL have the need" in prompt
    assert "no case studies" in prompt
    assert 'country or city\n      from "where"' in prompt


# --- the job ----------------------------------------------------------------------------


@pytest.fixture
def sessions(db_session, monkeypatch):
    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr(job, "async_session_factory", factory)
    return db_session


async def test_the_job_stores_the_plan_and_counts_the_model_call(sessions, monkeypatch):
    monkeypatch.setattr(settings, "customer_search_enabled", True)
    monkeypatch.setattr(job, "_llm", lambda budget, **limits: FakeModel(GOOD, budget))
    monkeypatch.setattr(job, "_github_fetcher", lambda: None)
    search, _ = await search_db.create_or_get_existing(
        sessions, caller_service="inroad-api", request_id="plan-1", brief=BRIEF
    )

    await job.find_customers({}, str(search.id))

    await sessions.refresh(search)
    assert search.status == "completed"
    assert search.plan["source"] == "model"
    assert search.plan["competitor_queries"] == GOOD["competitor_queries"]
    assert search.result["usage"]["llm_calls"] == 1
    assert search.result["timings"][0]["stage"] == "plan"


async def test_the_plan_is_the_first_stage():
    stages = default_stages(llm=None, search=None, policy=POLICY)

    assert [stage.name for stage in stages][0] == "plan"
    state = await CustomerSearchPipeline(stages).run(brief())
    assert state.plan is not None


# --- buyers for each customer type -------------------------------------------------------


def with_buyers(*lists: list[str]) -> dict:
    types = [{**t, "buyer_titles": b} for t, b in zip(GOOD["customer_types"], lists, strict=True)]
    return {**GOOD, "customer_types": types}


async def test_each_type_keeps_the_buyers_the_model_wrote_for_it():
    answer = with_buyers(["Head of Platform", "VP Engineering"], ["Organizer"], ["Director"])

    state = await plan_for(answer)

    assert entry(state.plan, "moving-to-containers").buyer_titles == [
        "Head of Platform",
        "VP Engineering",
    ]
    assert entry(state.plan, "devops-communities").buyer_titles == ["Organizer"]


async def test_the_same_buyers_for_every_type_are_caught_and_dropped():
    same = ["CTO", "Co-founder & CEO", "CEO"]

    state = await plan_for(with_buyers(same, list(reversed(same)), same))

    assert all(t.buyer_titles == [] for t in state.plan.customer_types)


def test_one_buyer_list_for_every_type_is_replaced_by_the_plans_own():
    same = ["CTO", "CEO"]
    value = brief(customer_types=[{**t, "buyer_titles": same} for t in BRIEF["customer_types"]])
    plan = SearchPlan(
        customer_types=[
            TypePlan(id="moving-to-containers", buyer_titles=["Head of Platform"]),
            TypePlan(id="devops-communities", buyer_titles=[]),
            TypePlan(id="training-centers", buyer_titles=["Training Director"]),
        ]
    )

    assert buyers_by_type(value, plan) == {
        "moving-to-containers": ["Head of Platform"],
        "devops-communities": same,
        "training-centers": ["Training Director"],
    }


def test_buyers_the_founder_wrote_per_type_are_kept():
    plan = SearchPlan(customer_types=[TypePlan(id="moving-to-containers", buyer_titles=["CTO"])])

    assert buyers_by_type(brief(), plan)["moving-to-containers"] == ["Head of Platform"]


def test_the_plan_asks_for_buyers_that_fit_each_type():
    assert '"buyer_titles"' in system_prompt(POLICY)


def _six_type_brief() -> CustomerSearchBrief:
    base = BRIEF["customer_types"]
    types = [
        {
            **base[i % 3],
            "id": f"type-{i}",
            "name": f"Customer type number {i} with a longer name",
            "description": "Teams that run many services and want their engineers to learn "
            "containers quickly, with labs they can open in the browser.",
            "signals": [f"Signal {i}.{n} about hiring and tooling changes" for n in range(4)],
            "buyer_titles": ["Head of Platform", "Engineering Manager", "Director of IT"],
        }
        for i in range(6)
    ]
    return brief(customer_types=types)


def _request_bytes(system: str, data: str) -> int:
    # Counted the way the providers count before sending (bytes as tokens).
    schema = SearchPlan.model_json_schema()
    instruction = f"{system}\n\nRespond with ONLY a single JSON object matching this "
    instruction += f"JSON Schema, no other text:\n{schema}"
    return len(instruction.encode()) + len(f"DOCUMENT CONTENT:\n{data}".encode()) + 64


def test_plan_request_with_six_customer_types_fits_the_planner_limit():
    size = _request_bytes(system_prompt(POLICY), source_data(_six_type_brief()))
    assert size < POLICY.plan_max_input


def test_planner_gets_its_own_provider():
    shared, planner = FakeModel(GOOD), FakeModel(GOOD)
    stages = default_stages(llm=shared, plan_llm=planner, search=None, policy=POLICY)
    plan_stage = next(s for s in stages if isinstance(s, PlanStage))
    assert plan_stage._llm is planner
