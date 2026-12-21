"""Customer search, stage 1: which of the seven searches run. The model
proposes, steps/plan/rules.py decides."""

from __future__ import annotations

from app.pipelines.founder_customers.core import searches
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.steps.plan.rules import (
    check_plan,
    fallback_plan,
    is_general_role,
)
from tests.founder_customers.test_plan import BRIEF, GOOD, brief

POLICY = CustomerSearchPolicy()


def on(plan: SearchPlan) -> set[str]:
    return {choice.name for choice in plan.searches if choice.use}


def proposed(types, searches_=None) -> SearchPlan:
    return SearchPlan.model_validate(
        {"competitor_queries": ["x"], "customer_types": types, "searches": searches_ or []}
    )


def company_only() -> dict:
    return {**BRIEF, "customer_types": BRIEF["customer_types"][:1]}


def test_a_technical_product_uses_the_company_searches():
    plan = check_plan(SearchPlan.model_validate(GOOD), brief(), POLICY)
    assert on(plan) == set(searches.SEARCH_NAMES)


def test_a_local_business_uses_places_and_not_github():
    local = {
        **BRIEF,
        "customer_types": [BRIEF["customer_types"][2]],
    }
    types = [{"id": "training-centers", "place_categories": ["vocational_and_technical_school"]}]
    plan = check_plan(proposed(types), brief(**local), POLICY)
    assert on(plan) == {searches.COMPETITOR_CUSTOMERS, searches.PLACES}


def test_communities_only():
    only = {**BRIEF, "customer_types": [BRIEF["customer_types"][1]]}
    plan = check_plan(
        proposed([{"id": "devops-communities", "web_queries": ["Docker meetup Lahore"]}]),
        brief(**only),
        POLICY,
    )
    assert searches.COMMUNITIES in on(plan)
    assert not on(plan) & {searches.WEB_SEARCH, searches.JOB_BOARDS, searches.GITHUB}


def test_a_search_the_model_forgot_runs_when_it_has_queries():
    plan = check_plan(
        proposed(GOOD["customer_types"], [{"name": "github", "use": False, "why": "no"}]),
        brief(),
        POLICY,
    )
    assert searches.GITHUB not in on(plan)
    assert searches.WEB_SEARCH in on(plan)


def test_a_search_with_no_queries_is_off():
    types = [{"id": "moving-to-containers", "need_phrases": ["migrate to Kubernetes"]}]
    plan = check_plan(proposed(types), brief(**company_only()), POLICY)
    assert searches.GITHUB not in on(plan)
    assert searches.JOB_BOARDS not in on(plan)
    assert searches.SAVED_DATA in on(plan)


def test_unknown_search_names_are_dropped():
    plan = check_plan(
        proposed(GOOD["customer_types"], [{"name": "tarot", "use": True}]), brief(), POLICY
    )
    assert {c.name for c in plan.searches} == set(searches.SEARCH_NAMES)


def test_the_model_turning_everything_off_still_leaves_every_type_a_search():
    off = [{"name": name, "use": False} for name in searches.SEARCH_NAMES]
    plan = check_plan(proposed(GOOD["customer_types"], off), brief(), POLICY)
    assert searches.WEB_SEARCH in on(plan)
    assert searches.COMMUNITIES in on(plan)
    company = plan.customer_types[0]
    assert company.web_queries


def test_the_fallback_plan_fills_searches_by_the_same_rules():
    plan = fallback_plan(brief(), POLICY)
    assert plan.source == "fallback"
    assert searches.WEB_SEARCH in on(plan)
    assert searches.COMMUNITIES in on(plan)
    assert searches.PLACES not in on(plan)


def test_general_job_titles_are_dropped():
    types = [
        {
            "id": "moving-to-containers",
            "hiring_roles": [
                "Software Engineer",
                "Senior Product Manager",
                "Web Scraping Engineer",
            ],
            "need_phrases": ["migrate to Kubernetes"],
        }
    ]
    plan = check_plan(proposed(types), brief(**company_only()), POLICY)
    assert plan.customer_types[0].hiring_roles == ["Web Scraping Engineer"]


def test_all_titles_general_leaves_an_empty_list():
    assert is_general_role("Sr. Software Engineer".replace(".", ""))
    types = [
        {
            "id": "moving-to-containers",
            "hiring_roles": ["Software Engineer"],
            "need_phrases": ["migrate to Kubernetes"],
        }
    ]
    plan = check_plan(proposed(types), brief(**company_only()), POLICY)
    assert plan.customer_types[0].hiring_roles == []
    assert searches.JOB_BOARDS not in on(plan)


def test_a_plan_with_no_choices_leaves_every_search_on():
    assert SearchPlan().is_on(searches.GITHUB)


class MustNotBeCalled:
    async def fetch(self, *args, **kwargs):
        raise AssertionError("a search that is off made a call")

    async def run(self, request):
        raise AssertionError("a search that is off made a call")


async def test_a_search_that_is_off_makes_no_call():
    from app.pipelines.founder_customers.schemas.plan import SearchChoice
    from app.pipelines.founder_customers.steps.companies.sources.discovery import DiscoveryLeads
    from app.pipelines.founder_customers.steps.companies.sources.github import GithubLeads
    from tests.founder_customers.test_companies import context

    plan = SearchPlan(
        searches=[SearchChoice(name=n, use=False) for n in searches.SEARCH_NAMES],
        customer_types=SearchPlan.model_validate(GOOD).customer_types,
    )
    ctx = context(plan=plan)

    assert await GithubLeads(MustNotBeCalled(), None).find(ctx) == []
    assert await DiscoveryLeads(MustNotBeCalled()).find(ctx) == []


def test_a_place_type_with_categories_keeps_places_on_whatever_the_model_says():
    from app.pipelines.founder_customers.schemas.plan import SearchChoice

    local = {**BRIEF, "customer_types": [BRIEF["customer_types"][2]]}
    types = [{"id": "training-centers", "place_categories": ["vocational_and_technical_school"]}]
    plan = check_plan(
        proposed(types, [SearchChoice(name=searches.PLACES, use=False).model_dump()]),
        brief(**local),
        POLICY,
    )
    assert searches.PLACES in on(plan)
