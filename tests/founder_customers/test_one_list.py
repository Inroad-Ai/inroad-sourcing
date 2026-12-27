"""The one list: websites for companies found by name, repeats merged, a fair
share of places for every search."""

from __future__ import annotations

import asyncio

import pytest

from app.domain.olostep import OlostepCallBudget, SearchHit
from app.net.fetcher import SafeFetcher
from app.pipelines.founder_customers.core import searches
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import (
    BriefAlreadyFound,
    FoundCompetitor,
    FoundCustomer,
    Proof,
)
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies.leads import (
    COMPANY_DISCOVERY,
    GITHUB,
    HN_POSTS,
    JOB_POSTS,
    NAMED,
    NEED,
    WEB_SEARCH,
    Lead,
    LeadProof,
    merge,
)
from app.pipelines.founder_customers.steps.one_list.rules import choose, linked_from, on_own_site
from app.pipelines.founder_customers.steps.one_list.stage import OneListStage
from app.pipelines.founder_customers.steps.research.site_reader import SiteReader
from app.services.own_pages import READ_POLICY, OwnPages
from tests.founder_customers.test_companies import POLICY, TYPE, state_with_plan
from tests.founder_customers.test_research import Site
from tests.mock_transport import StreamingMockTransport

ARTICLE = "https://vendor.example/stories/fincome"


class FakeLinks:
    def __init__(self, links: dict[str, list[str]] | Exception) -> None:
        self.links = links
        self.asked: list[str] = []

    async def read_links(self, urls, *, seconds):
        self.asked += urls
        if isinstance(self.links, Exception):
            raise self.links
        return self.links


def named(name: str, page: str = ARTICLE) -> Lead:
    return Lead(WEB_SEARCH, TYPE, name, None, "moves to Kubernetes", NAMED, LeadProof("x", page))


def lead(source=JOB_POSTS, domain="acme.io", name=None, match="migrate to Kubernetes") -> Lead:
    return Lead(
        source,
        TYPE,
        name,
        domain,
        match,
        NEED,
        LeadProof("We migrate", f"https://b.example/{domain}"),
    )


class FakeFind:
    """The Olostep client behind the website search."""

    def __init__(self, answers: dict[str, list[SearchHit]]) -> None:
        self.answers, self.queries = answers, []

    async def search(self, query):
        self.queries.append(query)
        return self.answers.get(query, [])

    def web(self) -> WebSearch:
        return WebSearch(self, OlostepCallBudget(50))


async def run(links, leads, *, competitors=(), website_search=None) -> SearchState:
    state = state_with_plan()
    state.leads, state.competitors = list(leads), list(competitors)
    await OneListStage(None, links, website_search, POLICY).run(state)
    return state


@pytest.mark.parametrize(
    ("name", "links", "domain"),
    [
        ("Fincome", ["https://vendor.example/", "https://www.fincome.co/en"], "fincome.co"),
        ("Moss", ["https://www.getmoss.com/"], "getmoss.com"),
        # The plain name wins over one that is nearly it.
        ("Moss", ["https://getmoss.com/", "https://moss.com/"], "moss.com"),
        # Two that fit equally well prove nothing.
        ("Wink", ["https://wink.com/", "https://wink.cloud/"], None),
        # A longer word is another company.
        ("Bend", ["https://bendigobank.com/", "https://spend.com/"], None),
        ("Medium", ["https://medium.com/@acme"], None),
        ("X", ["https://x.io/"], None),
    ],
)
def test_a_linked_website_must_carry_the_name(name, links, domain):
    assert linked_from(name, links) == domain


def test_a_company_that_wrote_the_page_is_on_its_own_site():
    assert on_own_site("Zūm Rails", ["https://www.zumrails.com/blogs/soc-2"]) == "zumrails.com"
    assert on_own_site("Zūm Rails", [ARTICLE]) is None


async def test_websites_come_from_the_pages_that_named_the_companies():
    links = FakeLinks({ARTICLE: ["https://fincome.co/"]})

    state = await run(
        links,
        [
            named("Fincome"),
            named("Credi2", "https://www.credi2.com/blog/iso"),
            named("Nowhere"),
            lead(domain="acme.io"),
        ],
    )

    assert {c.name or c.url: c.url for c in state.customers} == {
        "Fincome": "https://fincome.co",
        "Credi2": "https://credi2.com",
        "Nowhere": None,
        "acme.io": "https://acme.io",
    }
    assert links.asked == [ARTICLE]  # once, and not for a page on its own site
    assert (state.usage["websites_found"], state.usage["websites_wanted"]) == (2, 3)


async def test_a_website_search_finds_the_site_before_anything_is_cut_and_rejects_others():
    find = FakeFind(
        {
            "Fincome official website": [SearchHit("https://www.fincome.co/", "Fincome", "x")],
            "Moss official website": [SearchHit("https://other.example/moss", "Moss", "x")],
        }
    )

    state = await run(None, [named("Fincome"), named("Moss")], website_search=find.web())

    assert {c.name: c.url for c in state.customers} == {
        "Fincome": "https://fincome.co",
        "Moss": None,
    }
    assert find.queries == ["Fincome official website", "Moss official website"]


async def test_website_searches_are_capped_and_go_best_score_first():
    find = FakeFind({})
    leads = [named(f"Company{n}") for n in range(POLICY.max_website_searches + 2)]
    leads += [named("Strong"), lead(source=WEB_SEARCH, name="Strong", domain=None)]

    await run(None, leads, website_search=find.web())

    assert len(find.queries) == POLICY.max_website_searches
    assert find.queries[0] == "Strong official website"


async def test_a_company_with_no_website_stays_on_the_list():
    state = await run(None, [named("Nowhere")])
    assert [(c.name, c.url) for c in state.customers] == [("Nowhere", None)]


async def test_a_late_website_can_show_a_competitor_or_merge_two_rows():
    rival = FoundCompetitor(name="Fincome SAS", website="https://fincome.co", about="x")
    links = FakeLinks({ARTICLE: ["https://fincome.co/", "https://acme.io/"]})

    state = await run(
        links,
        [lead(domain="acme.io"), named("Acme"), named("Fincome")],
        competitors=[rival],
    )

    assert [(c.name or "", c.url) for c in state.customers if c.url][0][1] == "https://acme.io"
    assert [c.url for c in state.customers].count("https://acme.io") == 1
    assert all(c.url != "https://fincome.co" for c in state.customers)
    assert state.removed["competitors"] == 1


async def test_repeats_keep_both_sources_and_both_queries():
    state = await run(
        None,
        [
            lead(source=JOB_POSTS, domain="acme.io", match="migrate to Kubernetes"),
            lead(source=WEB_SEARCH, domain="acme.io", match="retailers moving to Kubernetes"),
        ],
    )

    [customer] = state.customers
    assert customer.found_by == [JOB_POSTS, WEB_SEARCH]
    assert [(w.source, w.query) for w in customer.found_with] == [
        (JOB_POSTS, "migrate to Kubernetes"),
        (WEB_SEARCH, "retailers moving to Kubernetes"),
    ]


async def test_one_big_search_cannot_fill_the_list():
    policy = CustomerSearchPolicy(max_candidates=10, max_per_search=3)
    leads = [lead(source=HN_POSTS, domain=f"big{n}.io") for n in range(30)]
    leads += [lead(source=GITHUB, domain=f"small{n}.io") for n in range(2)]
    state = state_with_plan()
    state.leads = leads

    await OneListStage(None, None, None, policy).run(state)

    listed = {c.url for c in state.customers}
    assert {"https://small0.io", "https://small1.io"} <= listed
    assert len(listed) == 10


def test_the_searches_take_turns_and_a_company_found_twice_takes_one_place():
    both = [
        lead(source=JOB_POSTS, domain="a.io"),
        lead(source=COMPANY_DISCOVERY, domain="a.io"),
        lead(source=COMPANY_DISCOVERY, domain="b.io"),
        lead(source=JOB_POSTS, domain="c.io"),
    ]
    chosen = choose(merge(both, max_proofs=3), limit=3, per_search=1, max_from_customer_pages=5)
    assert {c.domain for c in chosen} == {"a.io", "b.io", "c.io"}
    assert searches.search_of(COMPANY_DISCOVERY) == searches.JOB_BOARDS


async def test_the_usage_counts_each_search():
    state = await run(
        None,
        [lead(source=JOB_POSTS, domain="a.io"), lead(source=JOB_POSTS, domain="a.io", match="x")],
    )
    assert state.usage["searches"]["saved_data"] == {"found": 2, "merged": 1, "listed": 1}
    assert state.usage["searches"]["github"] == {"found": 0, "merged": 0, "listed": 0}


async def test_links_are_read_by_our_fetcher_and_only_where_robots_allows():
    page = '<a href="/about">Us</a><a href="https://fincome.co/#top">Fincome</a>'
    site = Site(
        pages={"/story": page, "/private/story": page}, robots="User-agent: *\nDisallow: /private"
    )
    reader = SiteReader(
        OwnPages(SafeFetcher(READ_POLICY, transport=StreamingMockTransport(site.handle)))
    )
    try:
        found = await reader.read_links(
            ["https://acme.example/story", "https://acme.example/private/story"], seconds=10
        )
    finally:
        await reader.aclose()
    assert found == {"https://acme.example/story": ["https://fincome.co/"]}


class SlowFind(FakeFind):
    """Each search waits until all the others have started, so one after
    another would never finish."""

    def __init__(self, answers, total: int, failing: str = "") -> None:
        super().__init__(answers)
        self.total, self.failing = total, failing
        self.all_started = asyncio.Event()

    async def search(self, query):
        self.queries.append(query)
        if len(self.queries) == self.total:
            self.all_started.set()
        await asyncio.wait_for(self.all_started.wait(), timeout=2)
        if query == self.failing:
            raise RuntimeError("down")
        return self.answers.get(query, [])


async def test_website_searches_run_at_the_same_time():
    names = ["Fincome", "Moss", "Pennylane"]
    answers = {
        f"{n} official website": [SearchHit(f"https://{n.lower()}.co/", n, "x")] for n in names
    }
    find = SlowFind(answers, total=3)

    state = await run(None, [named(n) for n in names], website_search=find.web())

    assert {c.name: c.url for c in state.customers} == {n: f"https://{n.lower()}.co" for n in names}


async def test_one_failed_website_search_does_not_stop_the_others():
    answers = {"Moss official website": [SearchHit("https://moss.co/", "Moss", "x")]}
    find = SlowFind(answers, total=2, failing="Fincome official website")

    state = await run(None, [named("Fincome"), named("Moss")], website_search=find.web())

    assert {c.name: c.url for c in state.customers} == {"Fincome": None, "Moss": "https://moss.co"}


# --- customers an earlier search already found -------------------------------------------


def already_found(state: SearchState, *, websites=(), names=()) -> SearchState:
    state.brief = state.brief.model_copy(
        update={"already_found": BriefAlreadyFound(websites=list(websites), names=list(names))}
    )
    return state


def community(name: str, url: str) -> FoundCustomer:
    return FoundCustomer(
        kind="community",
        name=name,
        url=url,
        customer_type="devops-communities",
        why="Meets every month",
        rank=1,
        proof=[Proof(quote="Meets every month", url=url)],
    )


async def test_companies_the_founder_already_has_leave_room_for_new_ones():
    state = already_found(
        state_with_plan(), websites=["https://www.old.io/"], names=["Named Before"]
    )
    state.leads = [lead(domain="old.io"), lead(domain="new.io"), named("Named Before")]

    await OneListStage(None, None, None, POLICY).run(state)

    assert [c.url for c in state.customers] == ["https://new.io"]
    assert state.removed["already_found"] == 2


async def test_places_and_communities_already_listed_are_matched_by_name_not_host():
    state = already_found(state_with_plan(), names=["Docker Lahore"])
    state.customers = [
        community("Docker Lahore", "https://meetup.com/docker-lahore"),
        community("Kubernetes Karachi", "https://meetup.com/k8s-karachi"),
    ]

    await OneListStage(None, None, None, POLICY).run(state)

    assert [c.name for c in state.customers if c.kind == "community"] == ["Kubernetes Karachi"]
    assert state.removed["already_found"] == 1


async def test_a_first_search_removes_nothing():
    state = state_with_plan()
    state.leads = [lead(domain="new.io")]

    await OneListStage(None, None, None, POLICY).run(state)

    assert "already_found" not in state.removed
