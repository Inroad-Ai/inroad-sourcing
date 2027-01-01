"""A search for one thing only: more competitors, who funds the known ones, or
a decision about companies an earlier search left unchecked."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from app.domain.olostep import SearchHit
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.runner import CustomerSearchPipeline
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.core.steps import short_stages
from app.pipelines.founder_customers.schemas.customer_search import CustomerSearchBrief
from app.pipelines.founder_customers.schemas.plan import SearchPlan
from app.pipelines.founder_customers.schemas.verdicts import Verdict
from app.pipelines.founder_customers.steps.competitors.stage import NO_MORE_NOTE, CompetitorStage
from app.pipelines.founder_customers.steps.plan.prompt import source_data
from tests.founder_customers.test_competitors import HITS, PICKS, QUERIES, FakeOlostep, web
from tests.founder_customers.test_competitors import FakeModel as AnswerModel
from tests.founder_customers.test_plan import BRIEF
from tests.founder_customers.test_research import DOCKER, FakeSites, page
from tests.founder_customers.test_research import FakeModel as VerdictModel

POLICY = CustomerSearchPolicy()
KILLERCODA = {"name": "Killercoda", "website": "https://killercoda.com", "about": "Scenarios."}
ACME = {"kind": "company", "name": "Acme", "url": "https://acme.example", "why": "Hiring."}


def ask(task: str, **values) -> CustomerSearchBrief:
    return CustomerSearchBrief.model_validate({**BRIEF, "task": task, **values})


class NeverReuse:
    async def find(self, brief):
        raise AssertionError("asking for more must search again")


async def more(model: AnswerModel, hits=HITS) -> SearchState:
    state = SearchState(
        brief=ask("competitors", known_competitors=[KILLERCODA]),
        plan=SearchPlan(competitor_queries=QUERIES),
    )
    await CompetitorStage(web(FakeOlostep(hits)), model, POLICY, NeverReuse()).run(state)
    return state


async def test_more_competitors_leaves_out_the_known_ones_and_never_reuses():
    model = AnswerModel({"competitors": [{"result": 1, "name": "KodeKloud", "about": "Labs."}]})
    state = await more(model)

    assert [c.name for c in state.competitors] == ["KodeKloud"]
    assert "killercoda.com" not in model.sent[0]


async def test_finding_only_known_competitors_says_so():
    known_only = {QUERIES[0]: [SearchHit("https://killercoda.com/", "Killercoda", "Scenarios")]}
    model = AnswerModel(PICKS)
    state = await more(model, known_only)

    assert state.competitors == [] and state.notes == [NO_MORE_NOTE]
    assert model.sent == []


def test_the_planner_hears_the_known_names_only_when_asked_for_more():
    known = {"known_competitors": [KILLERCODA]}
    assert json.loads(source_data(ask("competitors", **known)))["known_competitors"] == [
        "Killercoda"
    ]
    assert "known_competitors" not in json.loads(source_data(ask("all", **known)))


async def test_more_investors_searches_only_the_known_competitors():
    olostep = FakeOlostep({})
    stages = short_stages(llm=None, search=None, policy=POLICY, investor_search=web(olostep))
    model = AnswerModel({"investors": []})
    stages["investors"][0]._llm = model

    state = await CustomerSearchPipeline([], short=stages).run(
        ask("investors", known_competitors=[KILLERCODA])
    )

    assert len(olostep.queries) == 1 and "Killercoda" in olostep.queries[0]
    # They are not this search's finds.
    assert state.competitors == [] and state.customers == []


async def test_a_check_reads_and_decides_only_the_given_companies():
    sites = FakeSites({"https://acme.example": page(DOCKER)})
    model = VerdictModel(
        [
            Verdict(number=1, keep=True, fit="strong", why="They train people.", quote=DOCKER),
            Verdict(number=2, keep=False, reason="not_a_fit"),
        ]
    )
    stages = short_stages(llm=model, search=None, policy=POLICY, sites=sites)
    globex = {**ACME, "name": "Globex", "url": "https://globex.example"}

    state = await CustomerSearchPipeline([], short=stages).run(
        ask("check", check=[ACME, globex], known_competitors=[KILLERCODA])
    )

    assert [(c.name, c.checked) for c in state.customers] == [("Acme", True)]
    assert dict(state.removed) == {"not_a_fit": 1}
    assert "COMPETITORS: Killercoda" in model.asked[0]
    assert [t["stage"] for t in state.timings] == ["given", "research", "contacts"]


@pytest.mark.parametrize("task", ["check", "investors"])
def test_a_task_without_its_list_is_refused(task):
    with pytest.raises(ValidationError):
        ask(task)


def test_an_older_caller_that_sends_none_of_this_gets_a_full_search():
    brief = CustomerSearchBrief.model_validate(BRIEF)
    assert (brief.task, brief.rules, brief.check) == ("all", [], [])
