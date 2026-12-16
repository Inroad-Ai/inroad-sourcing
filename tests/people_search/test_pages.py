"""Stage 3, pages: a person stays only when the exact name is on the page,
the quote is the page's words, links come from the page."""

from __future__ import annotations

from datetime import UTC, datetime

from app.domain.llm import LLMCallBudget
from app.domain.olostep import OlostepCallBudget
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import Hit, SearchState
from app.pipelines.people_search.shared.founder_helpers import PageReads
from app.pipelines.people_search.steps.pages.prompt import NamedPerson
from app.pipelines.people_search.steps.pages.rules import quote_for, readable
from app.pipelines.people_search.steps.pages.stage import MODEL_FAILED_NOTE, PagesStage
from tests.people_search.fakes import (
    EVENT_PAGE,
    EVENT_URL,
    LIST_URL,
    TEAM_URL,
    FakeModel,
    OlostepFake,
    brief,
)

POLICY = PeopleSearchPolicy()
READ_AT = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
HITS = [
    Hit(EVENT_URL, "lu.ma", "Fintech Karachi Product Night: speakers", "", "event"),
    Hit(TEAM_URL, "sadapay.pk", "Our team | SadaPay", "", "company_site"),
    Hit(LIST_URL, "techblog.pk", "Top 10 fintech startups in Pakistan", "", "list"),
]


async def _run(model, *, reads: int = 10, llm_budget: LLMCallBudget | None = None):
    fake = OlostepFake()
    budget = OlostepCallBudget(reads)
    client = fake.client(budget)
    budget_llm = llm_budget or LLMCallBudget(4)
    if isinstance(model, FakeModel):
        model.budget = budget_llm
    state = SearchState(brief=brief(), hits=list(HITS), roles=["Product Manager"])
    stage = PagesStage(PageReads(client, budget), model, budget_llm, POLICY, clock=lambda: READ_AT)
    await stage.run(state)
    await client.aclose()
    return state, fake


async def test_an_invented_name_is_dropped_and_real_ones_keep_page_words():
    state, _ = await _run(FakeModel())

    names = [p.name for p in state.people]
    assert names == ["Ayesha Khan", "Bilal Ahmed"]
    assert state.removed["name_not_on_page"] == 1
    ayesha, bilal = state.people
    assert ayesha.sources[0].quote == "Ayesha Khan is a Senior Product Manager at Payfast."
    # Bilal's quote was not on the page, so the page's own words are used.
    assert "Bilal Ahmed, Product Manager at SadaPay" in bilal.sources[0].quote
    assert bilal.sources[0].quote in readable(EVENT_PAGE)
    assert ayesha.sources[0].url == EVENT_URL and ayesha.sources[0].seen_at == READ_AT
    assert ayesha.links.linkedin == "https://www.linkedin.com/in/ayesha-khan"
    assert ayesha.org_domain == "payfast.pk"


async def test_list_pages_give_companies_by_their_links():
    state, _ = await _run(FakeModel())

    assert [c.domain for c in state.companies] == ["nayapay.com", "abhi.com.pk"]


async def test_page_text_goes_only_in_the_data():
    model = FakeModel()
    await _run(model)

    _, system, data = next(c for c in model.calls if c[0] == "PagePeople")
    assert "Payfast" in data and "Payfast" not in system


async def test_without_a_model_no_people_page_is_paid_for():
    state, fake = await _run(None)

    scraped = [b["url_to_scrape"] for p, b in fake.requests if p == "scrapes"]
    assert EVENT_URL not in scraped
    assert MODEL_FAILED_NOTE in state.notes and state.people == []


async def test_no_page_is_read_when_no_model_call_is_left():
    spent = LLMCallBudget(1)
    spent.reserve()

    state, fake = await _run(FakeModel(), llm_budget=spent)

    assert EVENT_URL not in [b["url_to_scrape"] for _, b in fake.requests]
    assert state.people == []


def test_a_quote_without_the_name_is_replaced_by_the_pages_words():
    named = NamedPerson(name="Bilal Ahmed", quote="He will talk.", page=1)

    quote = quote_for(named, EVENT_PAGE, 300)

    assert quote is not None and "Bilal Ahmed" in quote and len(quote) <= 300


def test_a_long_quote_is_cut_around_the_name():
    page = "word " * 200 + "Bilal Ahmed spoke." + " word" * 200
    named = NamedPerson(name="Bilal Ahmed", quote="", page=1)

    quote = quote_for(named, page, 60)

    assert quote is not None and "Bilal Ahmed" in quote and len(quote) <= 60
