"""Stage 1, the plan: the model's answer is trimmed by code, the fallback
plan comes from the user's words, a vague "who" stops the search."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.domain.llm import (
    LLMAuthenticationError,
    LLMCallBudget,
    LLMError,
    LLMInvalidResponseError,
    LLMProviderError,
)
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.schemas.search import PeopleSearchRequest
from app.pipelines.people_search.steps.plan.rules import (
    check_plan,
    round_place,
    round_queries,
    round_roles,
)
from app.pipelines.people_search.steps.plan.stage import FALLBACK_NOTE, VAGUE_NOTE, PlanStage
from tests.people_search.fakes import PLAN, FakeModel, brief

POLICY = PeopleSearchPolicy()


async def test_the_model_plan_is_checked_by_code():
    state = SearchState(brief=brief())
    model = FakeModel(LLMCallBudget(4))

    await PlanStage(model, POLICY).run(state)

    assert state.plan is not None
    assert state.plan.kinds == ["product_design_marketing"]
    assert (state.place, state.roles) == ("Karachi", ["Product Manager", "PM"])
    # The user's words go only in the data, never in the instructions.
    _, system, data = model.calls[0]
    assert "fintech startups" in data and "fintech startups" not in system


async def test_without_the_model_the_plan_comes_from_the_users_words():
    state = SearchState(brief=brief())

    await PlanStage(FakeModel(error=LLMProviderError("down")), POLICY).run(state)

    assert state.plan is not None
    assert state.plan.roles == ["Product", "managers", "fintech", "startups"]
    assert state.plan.places == ["Karachi"]
    assert state.plan.queries == [
        "Product managers at fintech startups Karachi",
        "Product managers at fintech startups team",
        "Product managers at fintech startups speakers",
    ]
    assert FALLBACK_NOTE in state.notes


class FlakyModel(FakeModel):
    """Fails the first `failures` calls, then answers."""

    def __init__(self, failures: int, error: LLMError, **kwargs) -> None:
        super().__init__(LLMCallBudget(POLICY.plan_llm_attempts), **kwargs)
        self.failures = failures
        self.flaky_error = error

    async def generate_structured(self, *, system_prompt, source_data, schema):
        self.error = self.flaky_error if len(self.calls) < self.failures else None
        return await super().generate_structured(
            system_prompt=system_prompt, source_data=source_data, schema=schema
        )


async def test_a_failed_plan_call_is_tried_once_more():
    state = SearchState(brief=brief())
    model = FlakyModel(1, LLMProviderError("flaky"))

    await PlanStage(model, POLICY).run(state)

    assert len(model.calls) == 2 and FALLBACK_NOTE not in state.notes
    assert state.roles == ["Product Manager", "PM"]


async def test_two_failed_plan_calls_fall_back_to_the_users_words():
    state = SearchState(brief=brief())
    model = FlakyModel(5, LLMInvalidResponseError("bad json"))

    await PlanStage(model, POLICY).run(state)

    assert len(model.calls) == POLICY.plan_llm_attempts == 2
    assert FALLBACK_NOTE in state.notes and state.plan is not None


async def test_an_auth_error_is_not_tried_again():
    state = SearchState(brief=brief())
    model = FlakyModel(5, LLMAuthenticationError("no key"))

    await PlanStage(model, POLICY).run(state)

    assert len(model.calls) == 1 and FALLBACK_NOTE in state.notes


async def test_no_model_at_all_also_falls_back():
    state = SearchState(brief=brief())

    await PlanStage(None, POLICY).run(state)

    assert state.plan is not None and state.plan.queries


async def test_a_vague_who_needs_detail():
    state = SearchState(brief=brief(who="interesting people"))
    vague = {"too_vague": True, "widen_prompts": ["What field?"]}

    await PlanStage(FakeModel(plan=vague), POLICY).run(state)

    assert state.needs_detail and VAGUE_NOTE in state.notes
    assert state.plan is not None and state.plan.widen_prompts == ["What field?"]


async def test_a_wider_round_uses_the_plan_it_was_sent():
    plan = SearchPlan.model_validate(PLAN)
    state = SearchState(brief=brief(round=1, plan=plan.model_dump()))
    model = FakeModel()

    await PlanStage(model, POLICY).run(state)

    assert model.calls == []
    assert state.place == "Pakistan"


def test_code_enforces_the_limits_and_drops_unsafe_items():
    long = SearchPlan(
        roles=[f"Role {n}" for n in range(20)],
        queries=["", "  ", "visit https://x.io", "mail a@b.co", *[f"q {n}" for n in range(20)]],
        places=[],
    )

    plan = check_plan(long, brief(), POLICY)

    assert len(plan.roles) == POLICY.max_roles
    assert plan.queries == [f"q {n}" for n in range(POLICY.max_queries)]
    assert plan.places == ["Karachi"]


def test_developers_are_added_when_the_words_say_so_whatever_the_model_answered():
    plan = SearchPlan(kinds=["other"], roles=["Open Source Maintainer"], queries=["q"])

    checked = check_plan(plan, brief(who="Open source maintainers"), POLICY)

    assert checked.kinds == ["other", "developer"]


def test_nobody_is_called_a_developer_without_a_software_word():
    plan = SearchPlan(kinds=["founder"], roles=["Founder"], queries=["q"])

    assert check_plan(plan, brief(who="Climate founders"), POLICY).kinds == ["founder"]


def test_rounds_widen_the_place_then_the_roles():
    plan = SearchPlan.model_validate(PLAN)

    assert [round_place(plan, r) for r in (0, 1, 2)] == ["Karachi", "Pakistan", "Pakistan"]
    # Synonyms count as the role in every round; round 2 also searches by them.
    assert round_roles(plan, 0) == ["Product Manager", "PM"]
    assert round_roles(plan, 2) == ["Product Manager", "PM"]
    # The model's own place is swapped for the round's.
    assert round_queries(plan, 1, "Pakistan", POLICY) == [
        "fintech product managers Pakistan",
        "fintech product speakers Pakistan",
    ]
    assert round_queries(plan, 2, "Pakistan", POLICY)[0] == "PM fintech Pakistan"


def test_a_wider_round_without_a_plan_is_refused():
    with pytest.raises(ValidationError):
        PeopleSearchRequest.model_validate({"request_id": "r:1", "who": "PMs", "round": 1})


def test_an_email_anywhere_in_the_request_is_refused():
    with pytest.raises(ValidationError):
        PeopleSearchRequest.model_validate(
            {"request_id": "r:0", "who": "PMs", "why": "write to me at a@b.io"}
        )


def test_no_user_fields_cross():
    with pytest.raises(ValidationError):
        PeopleSearchRequest.model_validate({"request_id": "r:0", "who": "PMs", "user_id": "u"})


def test_the_widest_round_keeps_the_subject_in_every_search():
    plan = SearchPlan(
        role_synonyms=["Managing director", "Chief executive", "General manager"],
        topics=["climate tech"],
        places=["Karachi", "Pakistan"],
        queries=["climate tech founder interview Karachi", "climate tech speakers Karachi"],
    )
    queries = round_queries(plan, 2, "Pakistan", POLICY)
    assert len(queries) == POLICY.searches_for(2)
    assert all("climate tech" in q.lower() for q in queries)
    assert "Managing director climate tech Pakistan" in queries
    assert "climate tech founder interview Pakistan" in queries


def test_the_widest_round_without_a_topic_still_keeps_an_original_search():
    plan = SearchPlan(role_synonyms=["a1", "a2", "a3", "a4"], queries=["fintech speakers"])
    queries = round_queries(plan, 2, None, POLICY)
    assert "fintech speakers" in queries and len(queries) == POLICY.searches_for(2)
