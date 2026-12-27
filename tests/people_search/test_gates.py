"""Stage 4, gates: each rule removes a person for one reason, counted."""

from __future__ import annotations

import pytest

from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.schemas.search import FoundPerson, PersonSource
from app.pipelines.people_search.steps.gates.stage import NONE_KEPT_NOTE, GatesStage
from tests.people_search.fakes import brief


def person(name="Ayesha Khan", title="Product Manager", org="Payfast", quote=None, **extra):
    return FoundPerson(
        name=name,
        title=title,
        org=org,
        sources=[
            PersonSource(url="https://lu.ma/x", kind="event", quote=quote or f"{name} speaks.")
        ],
        found_by=["event"],
        **extra,
    )


async def gate(*people, kinds=(), roles=("Product Manager",), **brief_values):
    state = SearchState(
        brief=brief(**brief_values),
        plan=SearchPlan(kinds=list(kinds)),
        roles=list(roles),
        people=list(people),
    )
    await GatesStage(PeopleSearchPolicy()).run(state)
    return state


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (person(name="Ayesha"), "not_a_name"),
        (person(name="Sales Team"), "not_a_name"),
        (
            person(name="Senior Director of Product", title="Senior director of product"),
            "not_a_name",
        ),
        (person(name="Info 2026"), "not_a_name"),
        (person(quote="She speaks."), "name_not_in_quote"),
        (person(title=None, org=None), "no_title_or_org"),
        (person(title="Software Engineer"), "role_does_not_fit"),
        (person(title="Product Manager and Investor"), "advisor_investor_or_board"),
        (person(title="Board Member, Product Manager"), "advisor_investor_or_board"),
    ],
)
async def test_each_rule_removes_and_counts(bad, reason):
    state = await gate(bad)

    assert state.people == [] and state.removed == {reason: 1}
    assert NONE_KEPT_NOTE in state.notes


@pytest.mark.parametrize(
    "good",
    [
        person(),
        person(name="Mary-Jane O'Neil"),
        person(name="J. R. Smith"),
        person(title="Senior Product Managers, Payments"),
        person(title=None, org="Payfast"),
    ],
)
async def test_each_rule_lets_a_good_person_through(good):
    roles = () if good.title is None else ("Product Manager",)

    state = await gate(good, roles=roles)

    assert [p.name for p in state.people] == [good.name]


async def test_a_modifier_in_the_role_is_not_required():
    state = await gate(person(title="Co-founder & CEO"), roles=("Startup Founder",))

    assert [p.name for p in state.people] == ["Ayesha Khan"]


async def test_investors_stay_when_the_plan_asks_for_them():
    state = await gate(person(title="Investor"), kinds=["investor"], roles=())

    assert len(state.people) == 1


async def test_skipped_names_and_domains():
    state = await gate(
        person(name="Ayesha Khan"),
        person(name="Bilal Ahmed", org_domain="mail.sadapay.pk"),
        skip_names=["ayesha  KHAN"],
        skip_domains=["sadapay.pk"],
    )

    assert state.people == []
    assert state.removed == {"skipped_name": 1, "skipped_domain": 1}


async def test_left_out_words_remove_a_person():
    state = await gate(person(title="Recruiter, Product Manager"), leave_out=["recruiters"])

    assert state.removed == {"left_out": 1}


async def test_a_repeat_is_merged_with_its_sources():
    first = person()
    again = person()
    again.sources[0].url = "https://news.io/a"
    again.found_by = ["article"]

    state = await gate(first, again)

    [kept] = state.people
    assert [s.url for s in kept.sources] == ["https://lu.ma/x", "https://news.io/a"]
    assert kept.found_by == ["event", "article"] and state.removed == {"duplicate": 1}


async def test_at_most_three_per_org():
    names = ["Ayesha Khan", "Bilal Ahmed", "Sara Malik", "Usman Tariq"]

    state = await gate(*(person(name=n) for n in names))

    assert len(state.people) == 3 and state.removed == {"too_many_from_org": 1}


# --- title matching (S0) ------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "role", "kept"),
    [
        ("Head of Product", "Product Manager", True),
        ("Marketing Manager", "Product Manager", False),
        ("Founder & CEO", "Founder", True),
        ("CTO", "Software Engineer", False),
    ],
)
async def test_a_title_fits_the_role_by_its_field(title, role, kept):
    state = await gate(person(title=title), roles=(role,))

    assert bool(state.people) is kept
    if not kept:
        assert state.removed == {"role_does_not_fit": 1}


async def test_github_people_are_exempt_from_title_checks():
    dev = person(title=None, org=None)
    dev.found_by = ["github"]
    dev.sources[0].kind = "github"

    state = await gate(dev, roles=("Maintainer",))

    assert [p.name for p in state.people] == ["Ayesha Khan"]


@pytest.mark.parametrize(
    "title",
    ["Former Product Manager", "Ex-Product Manager", "Product Manager, previously at Uber",
     "Retired Product Manager"],
)  # fmt: skip
async def test_a_past_role_is_not_current(title):
    state = await gate(person(title=title))

    assert state.people == [] and state.removed == {"not_current": 1}


async def test_preview_keeps_the_same_people_without_touching_the_state():
    state = SearchState(
        brief=brief(),
        plan=SearchPlan(),
        roles=["Product Manager"],
        people=[person(), person(name="Hira Noor", title="Cook"), person()],
    )
    stage = GatesStage(PeopleSearchPolicy())
    shown = stage.preview(state)
    assert [p.name for p in shown] == ["Ayesha Khan"]
    assert len(state.people) == 3
    assert not state.removed
    await stage.run(state)
    assert [p.name for p in state.people] == [p.name for p in shown]
