"""The founder's own rules, answered by the deciding model with words that were
really read. A made-up quote, or a date that is too old, answers nothing."""

from __future__ import annotations

from datetime import date

import pytest

from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.schemas.customer_search import BriefRule, Proof
from app.pipelines.founder_customers.schemas.verdicts import RuleVerdict, Verdict
from app.pipelines.founder_customers.steps.research.facts import best_lines
from app.pipelines.founder_customers.steps.research.prompt import CustomerFacts, system_prompt
from app.pipelines.founder_customers.steps.research.rule_answers import dates_in
from app.pipelines.founder_customers.steps.research.rules import decide
from tests.founder_customers.test_research import (
    DOCKER,
    POLICY,
    FakeModel,
    FakeSites,
    brief,
    customer,
    full_site,
    page,
    run,
)

TODAY = date(2026, 12, 31)
CHAT = BriefRule(id="own-1", text="Has a support chat")
RECENT = BriefRule(id="recent", text="Said something lately", within_days=180)
NEWS = "12 November 2026: we opened our second training centre."


def answered(given: list[RuleVerdict], *lines: str, rules=(CHAT, RECENT), **values):
    facts = CustomerFacts(1, customer("Acme", **values), lines=lines)
    kept, _, _ = decide(
        [facts],
        [Verdict(number=1, keep=True, rules=given)],
        pages={1: [page("\n".join(lines))]},
        excluded_kinds=[],
        max_quote_chars=300,
        max_proofs=3,
        giant_staff=2000,
        founder_rules=rules,
        today=TODAY,
    )
    return kept[0].rules


def test_an_answer_keeps_the_words_and_the_page_they_are_on():
    [answer] = answered([RuleVerdict(rule=1, answer="Yes", quote=DOCKER)], DOCKER)

    assert (answer.id, answer.answer, answer.quote) == ("own-1", "yes", DOCKER)
    assert answer.url == "https://acme.example" and answer.date is None


def test_words_the_search_found_elsewhere_count_with_their_own_page():
    proof = Proof(quote=DOCKER, url="https://jobs.example/1")
    [answer] = answered([RuleVerdict(rule=1, answer="no", quote=DOCKER)], proof=[proof])

    assert (answer.answer, answer.url) == ("no", "https://jobs.example/1")


@pytest.mark.parametrize(
    "given",
    [
        RuleVerdict(rule=1, answer="yes", quote="We answer every chat within a minute."),
        RuleVerdict(rule=1, answer="yes"),
        RuleVerdict(rule=1, answer="maybe", quote=DOCKER),
        RuleVerdict(rule=9, answer="yes", quote=DOCKER),
        RuleVerdict(rule=0, answer="yes", quote=DOCKER),
    ],
)
def test_nothing_is_answered_without_words_that_were_read(given):
    assert answered([given], DOCKER) == []


def test_a_rule_about_time_needs_a_date_inside_it():
    old = "In March 2024 we moved every service to containers."
    assert answered([RuleVerdict(rule=2, answer="yes", quote=DOCKER)], DOCKER) == []
    assert answered([RuleVerdict(rule=2, answer="yes", quote=old)], old) == []
    assert answered([RuleVerdict(rule=2, answer="no", quote=old)], old) == []

    [answer] = answered([RuleVerdict(rule=2, answer="yes", quote=NEWS)], NEWS)
    assert answer.date == "2026-11-12"


def test_the_first_answer_to_a_rule_stands():
    given = [
        RuleVerdict(rule=1, answer="yes", quote=DOCKER),
        RuleVerdict(rule=1, answer="no", quote=DOCKER),
    ]
    assert [a.answer for a in answered(given, DOCKER)] == ["yes"]


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Posted 2026-08-09", [date(2026, 8, 9)]),
        ("9th August, 2026", [date(2026, 8, 9)]),
        ("Aug 9, 2026", [date(2026, 8, 9)]),
        ("since February 2026", [date(2026, 2, 28)]),
        ("31 February 2026 and 2026-13-40", []),
        ("Founded in 2026", []),
    ],
)
def test_dates_are_read_however_they_are_written(text, found):
    assert [d for d in dates_in(text) if d in found] == found
    assert bool(dates_in(text)) == bool(found)


def test_a_line_with_a_date_is_picked_only_when_a_rule_needs_one():
    pages = [page(f"{DOCKER}\n{NEWS}")]
    room = len(DOCKER) + 5

    assert best_lines(pages, set(), max_chars=room) == [DOCKER]
    assert best_lines(pages, set(), max_chars=room, dates=True) == [NEWS]


async def test_the_rules_reach_the_model_and_its_answers_reach_the_customer():
    asked = brief().model_copy(update={"rules": [CHAT]})
    sites = FakeSites({"https://acme.example": page(DOCKER)})
    given = [RuleVerdict(rule=1, answer="yes", quote=DOCKER)]
    model = FakeModel([Verdict(number=1, keep=True, rules=given)])

    state = await run([customer("Acme")], model, sites, asked)

    assert "RULE 1 | Has a support chat" in model.asked[0]
    assert [a.id for a in state.customers[0].rules] == ["own-1"]


def test_without_rules_the_model_is_asked_nothing_more():
    assert "RULE" not in system_prompt(POLICY)
    assert "RULE" in system_prompt(POLICY, with_rules=True)


async def test_with_rules_fewer_customers_go_in_one_call():
    customers, sites = full_site(41)
    asked = brief().model_copy(update={"rules": [CHAT]})
    model = FakeModel(
        [Verdict(number=n, keep=True) for n in range(1, 22)],
        [Verdict(number=n, keep=True) for n in range(22, 42)],
    )

    await run(customers, model, sites, asked)
    assert len(model.asked) == 2


def test_the_most_calls_stay_inside_the_ones_kept_for_deciding():
    policy = CustomerSearchPolicy()
    waves = 1 + -(-policy.decide_batch // policy.decide_batch_with_rules)
    assert waves <= policy.reserved_decide_calls
