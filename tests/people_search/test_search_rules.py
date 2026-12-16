"""Stage 2's rules: how a web result is sorted, and the companies it gives."""

from __future__ import annotations

import pytest

from app.domain.olostep import OlostepCallBudget
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import Hit, SearchState
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.shared.founder_helpers import WebSearch
from app.pipelines.people_search.steps.search.rules import classify, company_of
from app.pipelines.people_search.steps.search.stage import NO_WEB_SEARCH_NOTE, SearchStage
from tests.people_search.fakes import PLAN, OlostepFake, brief


@pytest.mark.parametrize(
    ("url", "title", "snippet", "kind"),
    [
        ("https://acme.com/about/team", "Acme", "", "company_site"),
        ("https://acme.com/leadership", "Leadership at Acme", "", "company_site"),
        ("https://acme.com/x", "Meet the founders | Acme", "", "company_site"),
        ("https://lu.ma/abc", "Fintech night", "", "event"),
        ("https://www.meetup.com/pm-karachi/", "PM Karachi", "", "event"),
        ("https://sessionize.com/devconf", "DevConf", "", "event"),
        ("https://conf.io/2026", "Agenda and speakers", "", "event"),
        ("https://blog.io/x", "Top 10 fintech startups", "", "list"),
        ("https://blog.io/y", "Best 25 tools for PMs", "", "list"),
        ("https://news.io/a", "An interview with a fintech CEO", "", "article"),
        ("https://news.io/b", "Payments in 2026", "Product Manager on payments", "article"),
        ("https://www.linkedin.com/in/jane", "Jane | LinkedIn", "", None),
        ("https://x.com/jane", "Jane", "", None),
        ("https://en.wikipedia.org/wiki/Fintech", "Fintech", "", None),
        ("https://linktr.ee/jane", "Jane", "", None),
        ("https://youtube.com/watch?v=1", "Speakers panel", "", None),
        ("https://shop.io/p", "Buy shoes", "Free delivery", None),
    ],
)
def test_classification(url, title, snippet, kind):
    assert classify(url, title, snippet, roles=["Product Manager"]) == kind


def test_a_stop_host_is_matched_exactly_not_by_suffix():
    assert classify("https://dropbox.com/team", "Team", "") == "company_site"


def test_a_team_page_gives_the_company_by_its_own_name():
    hit = Hit(
        "https://sadapay.pk/about/team", "sadapay.pk", "Our team | SadaPay", "", "company_site"
    )

    company = company_of(hit)

    assert (company.domain, company.name, company.source_url) == ("sadapay.pk", "SadaPay", hit.url)


async def test_the_stage_keeps_people_pages_and_counts_the_rest():
    fake = OlostepFake()
    budget = OlostepCallBudget(6)
    client = fake.client(budget)
    state = SearchState(brief=brief(), plan=SearchPlan.model_validate(PLAN), place="Karachi")

    await SearchStage(WebSearch(client, budget), PeopleSearchPolicy()).run(state)
    await client.aclose()

    assert [h.kind for h in state.hits] == ["event", "company_site", "list"]
    assert state.removed["not_about_people"] == 1
    assert [c.domain for c in state.companies] == ["sadapay.pk"]
    assert [b["query"] for _, b in fake.requests] == [
        "fintech product managers Karachi",
        "fintech product speakers Karachi",
    ]


async def test_a_skipped_domain_is_not_a_company():
    fake = OlostepFake()
    budget = OlostepCallBudget(6)
    client = fake.client(budget)
    state = SearchState(
        brief=brief(skip_domains=["sadapay.pk"]), plan=SearchPlan.model_validate(PLAN)
    )

    await SearchStage(WebSearch(client, budget), PeopleSearchPolicy()).run(state)
    await client.aclose()

    assert state.companies == []


async def test_no_web_search_leaves_a_note():
    state = SearchState(brief=brief(), plan=SearchPlan.model_validate(PLAN))

    await SearchStage(None, PeopleSearchPolicy()).run(state)

    assert state.notes == [NO_WEB_SEARCH_NOTE]
