"""Stage 2's rules: how a web result is sorted, and the companies it gives."""

from __future__ import annotations

import pytest

from app.domain.olostep import OlostepCallBudget
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import Hit, SearchState
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.shared.founder_helpers import WebSearch
from app.pipelines.people_search.steps.search.rules import (
    best_pages,
    classify,
    company_of,
    host_of,
    is_directory_host,
    names_the_site,
    not_a_company,
    page_key,
)
from app.pipelines.people_search.steps.search.stage import NO_WEB_SEARCH_NOTE, SearchStage
from tests.people_search.fakes import PLAN, OlostepFake, brief


@pytest.mark.parametrize(
    ("url", "title", "snippet", "kind"),
    [
        ("https://acme.com/about/team", "Our team | Acme", "", "company_site"),
        ("https://acme.com/leadership", "Leadership - Acme", "", "company_site"),
        ("https://acme-labs.io/people", "People: Acme Labs", "", "company_site"),
        # A people title alone is not a company page any more.
        ("https://acme.com/x", "Meet the founders | Acme", "", "article"),
        # A team path whose title names another company is not this site's.
        ("https://blog.io/about", "Our team | Payfast", "", "article"),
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
        # Sample CVs name people who do not exist.
        ("https://nurse-cv.com/", "Band 5 nurse example", "Product Manager", None),
        ("https://help.io/x", "Product Manager resume example", "", None),
        ("https://rocketreach.co/jane", "Jane, Product Manager", "", None),
    ],
)
def test_classification(url, title, snippet, kind):
    assert classify(url, title, snippet, roles=["Product Manager"]) == kind


def test_a_stop_host_is_matched_exactly_not_by_suffix():
    assert classify("https://dropbox.com/team", "Team | Dropbox", "") == "company_site"


@pytest.mark.parametrize(
    ("url", "title", "snippet"),
    [
        ("https://www.mediabistro.com/about", "About | Mediabistro", "Jobs for media people"),
        (
            "https://aquenttalent.com/about-us",
            "About us | Aquent Talent",
            "Creative staffing and talent acquisition for design teams.",
        ),
        ("https://acme.com/careers/team", "Team | Acme", ""),
        ("https://acme.com/team", "Team | Acme", "We are hiring: see our vacancies"),
        ("https://jobs.lever.co/acme", "Acme team", ""),
        # What "product managers at climate startups" found on 2026-12-27.
        ("https://ecoroles.com/product-manager-jobs-london", "Product Managers in London", ""),
        ("https://inclimate.com/climate-jobs/london/product", "Product, London", ""),
        ("https://jobs.sjfventures.com/companies/revalue", "Product Manager @ Revalue", ""),
        ("https://workingreen.example/offers/1", "Product climate jobs: 19 open roles", ""),
    ],
)
def test_job_boards_and_recruiters_are_not_companies(url, title, snippet):
    assert not_a_company(url, title, snippet)
    assert classify(url, title, snippet) is None


def test_an_agency_about_page_titled_for_its_trade_is_not_a_company():
    url, title = "https://designmonks.co/about", "About Us - Design Monks | UI/UX Design Agency"

    assert classify(url, title, "") != "company_site"


def test_the_title_must_name_the_site():
    assert names_the_site("Our team | SadaPay", "sadapay.pk")
    assert names_the_site("Team - Bank Alfalah", "bankalfalah.com")
    assert names_the_site("Team | Monzo", "monzo.co.uk")
    assert not names_the_site("Team | Payfast", "sadapay.pk")


@pytest.mark.parametrize(
    "host",
    ["adplist.org", "www.mentorcruise.com", "topmate.io", "clarity.fm", "growthmentor.com"],
)
def test_mentor_directories_are_not_read_for_people(host):
    assert is_directory_host(host)


async def test_the_stage_counts_directory_pages_and_non_companies():
    hits = {
        "https://adplist.org/mentors/expertise/product-management": "Product mentors",
        "https://www.mediabistro.com/about": "About | Mediabistro",
        "https://lu.ma/fintech": "Fintech night",
    }
    fake = OlostepFake(
        search=lambda q: [{"url": u, "title": t, "description": ""} for u, t in hits.items()]
    )
    budget = OlostepCallBudget(6)
    client = fake.client(budget)
    plan = SearchPlan.model_validate(PLAN | {"queries": ["one"]})
    state = SearchState(brief=brief(), plan=plan)

    await SearchStage(WebSearch(client, budget), PeopleSearchPolicy()).run(state)
    await client.aclose()

    assert [h.host for h in state.hits] == ["lu.ma"]
    assert state.removed["directory_page"] == 1
    assert state.removed["not_a_company"] == 1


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
        "fintech product managers Karachi -site:linkedin.com",
        "fintech product speakers Karachi -site:linkedin.com",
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


def _hit(url: str, title: str, snippet: str = "", kind: str = "article") -> Hit:
    return Hit(url, host_of(url), title, snippet, kind)


def test_a_page_about_steve_jobs_is_not_a_job_page():
    assert not not_a_company("https://news.io/steve-jobs-interview", "Steve Jobs interview")


def test_pages_that_name_someone_with_the_role_are_read_first():
    zevero = "Climate tech platform Zevero appoints Nick Donoghue as Head of Product"
    hits = [
        _hit("https://a.io/trends", "Climate trends in 2026"),
        _hit("https://b.io/zevero", zevero),
        _hit("https://c.io/zevero", f"{zevero} | C News"),  # the same story again
        _hit("https://d.io/interview", "Interview with a climate founder"),
        _hit("https://a.io/two", "Carbon markets explained"),
        _hit("https://a.io/three", "Policy outlook for winter"),
    ]
    best = best_pages(hits, ["Head of Product"], limit=4)
    assert [h.url for h in best] == [
        "https://b.io/zevero",
        "https://d.io/interview",
        "https://a.io/trends",
        "https://a.io/two",  # at most two pages of one site
    ]


def test_pages_already_being_read_count_in_the_rules():
    taken = [
        _hit("https://a.io/1", "Climate founders speak"),
        _hit("https://a.io/2", "Water startups grow"),
    ]
    hits = [
        *taken,
        _hit("https://a.io/3", "Third page of one site"),
        _hit("https://b.io/1", "Climate founders speak"),
        _hit("https://c.io/1", "Solar engineers interviewed"),
    ]
    assert [h.url for h in best_pages(hits, [], 5, taken)] == ["https://c.io/1"]


def test_the_same_page_with_and_without_www_is_one_page():
    assert page_key("https://www.ealing.news/a/") == page_key("http://ealing.news/a")
    assert page_key("https://ealing.news/a?p=1") != page_key("https://ealing.news/a?p=2")


def test_a_headline_is_not_the_companys_name():
    title = "Meet the Talented Minds Driving Asaan Ghar Forward"
    hit = _hit("https://asaanghar.com/about-us/agfl-team/", title, kind="company_site")
    assert company_of(hit).name == "Asaan Ghar"
