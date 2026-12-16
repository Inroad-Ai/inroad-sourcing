"""The founder helpers people search reuses (shared/founder_helpers.py).
These pin what this pipeline relies on: if a founder change breaks one, this
file fails on that change, before people search does."""

from __future__ import annotations

import inspect

from app.domain.llm import LLMBudgetExceededError, LLMCallBudget
from app.domain.olostep import OlostepCallBudget
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.shared import founder_helpers as helpers
from tests.people_search.fakes import EVENT_URL, FakeModel, OlostepFake


async def test_web_search_returns_hits_and_reports_searches_and_credits():
    fake = OlostepFake()
    budget = OlostepCallBudget(2)
    client = fake.client(budget)
    search = helpers.WebSearch(client, budget, None)

    hits = await search.search("fintech")
    await client.aclose()

    assert hits and hits[0].url == EVENT_URL
    usage = search.usage()
    assert (usage["olostep_searches"], usage["olostep_credits"]) == (1, 15)
    assert {"web_search_cache_hits"} <= usage.keys() and search.is_down is False


async def test_page_reads_return_text_and_report_reads_and_credits():
    fake = OlostepFake()
    budget = OlostepCallBudget(1)
    client = fake.client(budget)
    pages = helpers.PageReads(client, budget, None)

    text = await pages.read(EVENT_URL)
    refused = await pages.read("https://lu.ma/other")
    await client.aclose()

    assert text and refused is None
    usage = pages.usage()
    assert (usage["olostep_page_reads"], usage["olostep_credits"]) == (1, 1)
    assert "page_read_cache_hits" in usage
    assert fake.count("scrapes") == 1  # the refused read was never sent


async def test_ask_returns_the_schema_and_takes_a_rate_limit_wait():
    params = inspect.signature(helpers.ask).parameters
    assert {"system_prompt", "source_data", "schema", "rate_limit_wait"} <= params.keys()

    answer = await helpers.ask(
        FakeModel(), system_prompt="s", source_data="d", schema=SearchPlan, rate_limit_wait=0
    )

    assert isinstance(answer, SearchPlan)


def test_data_room_is_the_bytes_left_for_data():
    assert 0 < helpers.data_room("s", SearchPlan, max_input=20_000) < 20_000


def test_budget_share_spends_from_the_whole():
    whole = LLMCallBudget(2)
    share = helpers.BudgetShare(whole, keep=1)

    share.reserve()

    assert whole.calls == 1
    try:
        share.reserve()
    except LLMBudgetExceededError:
        pass
    else:
        raise AssertionError("the kept call was spent")
