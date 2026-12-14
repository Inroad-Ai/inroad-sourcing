"""Between steps 5 and 6: a company found by name only gets the website a
published page gives it, and never a guessed one."""

from __future__ import annotations

import pytest

from app.net.fetcher import SafeFetcher
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.schemas.customer_search import FoundCompetitor, Proof
from app.pipelines.founder_customers.steps.research.site_reader import READ_POLICY, SiteReader
from app.pipelines.founder_customers.steps.websites.rules import linked_from, on_own_site
from app.pipelines.founder_customers.steps.websites.stage import WebsiteStage
from tests.founder_customers.test_research import Site, brief, customer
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


def named(name: str, page: str = ARTICLE):
    return customer(name, url=None, proof=[Proof(quote=f"{name} got certified", url=page)])


async def run(links, *customers, competitors=()) -> SearchState:
    state = SearchState(brief=brief(), customers=list(customers), competitors=list(competitors))
    await WebsiteStage(links, CustomerSearchPolicy()).run(state)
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
    own = named("Credi2", "https://www.credi2.com/blog/iso")
    known = customer("Acme")

    state = await run(links, named("Fincome"), own, named("Nowhere"), known)

    assert {c.name: c.url for c in state.customers} == {
        "Fincome": "https://fincome.co",
        "Credi2": "https://credi2.com",
        "Nowhere": None,
        "Acme": known.url,
    }
    assert links.asked == [ARTICLE]  # once, and not for a page on its own site
    assert (state.usage["websites_found"], state.usage["websites_wanted"]) == (2, 3)


async def test_a_website_can_show_a_competitor_or_a_company_already_listed():
    rival = FoundCompetitor(name="Fincome SAS", website="https://fincome.co", about="x")
    links = FakeLinks({ARTICLE: ["https://fincome.co/", "https://acme.example/"]})

    state = await run(
        links,
        customer("Acme", url="https://acme.example"),
        named("Acme"),
        named("Fincome"),
        competitors=[rival],
    )

    assert [(c.name, c.url) for c in state.customers] == [("Acme", "https://acme.example")]
    assert state.removed["competitors"] == 1


async def test_groups_are_left_alone_and_a_broken_reader_costs_nothing():
    group = customer("Fincome", kind="community", url=None)
    links = FakeLinks({})
    assert (await run(links, group)).customers == [group] and links.asked == []
    for reader in (None, FakeLinks(RuntimeError("down"))):
        state = await run(reader, named("Fincome"))
        assert [c.url for c in state.customers] == [None]


async def test_links_are_read_by_our_fetcher_and_only_where_robots_allows():
    page = '<a href="/about">Us</a><a href="https://fincome.co/#top">Fincome</a>'
    site = Site(
        pages={"/story": page, "/private/story": page}, robots="User-agent: *\nDisallow: /private"
    )
    reader = SiteReader(SafeFetcher(READ_POLICY, transport=StreamingMockTransport(site.handle)))
    try:
        found = await reader.read_links(
            ["https://acme.example/story", "https://acme.example/private/story"], seconds=10
        )
    finally:
        await reader.aclose()
    assert found == {"https://acme.example/story": ["https://fincome.co/"]}
