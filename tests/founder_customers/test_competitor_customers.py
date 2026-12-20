"""Step 4.1: the customers each competitor shows off. Our own fetcher reads
first; Olostep only fills a gap and never reads what a site refused."""

from __future__ import annotations

from app.domain.olostep import OlostepCallBudget, SearchHit
from app.net.fetcher import SafeFetcher
from app.pipelines.founder_customers.schemas.customer_search import FoundCompetitor
from app.pipelines.founder_customers.shared.own_pages import READ_POLICY, OwnPages
from app.pipelines.founder_customers.shared.web_search import WebSearch
from app.pipelines.founder_customers.steps.companies.customer_pages import (
    customer_names,
    customers_link,
)
from app.pipelines.founder_customers.steps.companies.sources.competitor_customers import (
    CompetitorCustomers,
)
from app.pipelines.founder_customers.steps.companies.sources.named import NamedLeads
from tests.founder_customers.test_companies import context
from tests.founder_customers.test_research import Site
from tests.mock_transport import StreamingMockTransport

HOME = '<html><body><a href="/product">Product</a> <a href="/customers">Customers</a></body></html>'
PAGE = (
    "<html><body>"
    '<img alt="Acme logo" src="/a.svg"><img alt="Beta Corp" src="/b.png">'
    '<img alt="Delta" src="/d.png"><a href="https://gamma.io">Gamma</a>'
    "</body></html>"
)
RENDERED = "![Acme](a.svg) ![Beta Corp](b.png) ![Delta](d.png) [Gamma](https://gamma.io)"
RIVAL = FoundCompetitor(name="Vanta", website="https://vanta.example", about="x")


class FakeBrowser:
    def __init__(self, markdown: str | None = None) -> None:
        self.markdown, self.urls = markdown, []

    async def read(self, url):
        self.urls.append(url)
        return self.markdown


class FakeClient:
    def __init__(self, hits: list[SearchHit] | None = None) -> None:
        self.hits, self.queries = hits or [], []

    async def search(self, query):
        self.queries.append(query)
        return self.hits


def reader(site: Site, browser=None, client: FakeClient | None = None) -> CompetitorCustomers:
    own = OwnPages(SafeFetcher(READ_POLICY, transport=StreamingMockTransport(site.handle)))
    search = WebSearch(client, OlostepCallBudget(5)) if client else None
    return CompetitorCustomers(own, browser, search)


def test_html_and_markdown_are_read_by_the_same_rules():
    assert customers_link(HOME, "https://vanta.example") == "https://vanta.example/customers"
    html = customer_names(PAGE, "https://vanta.example/customers", competitor="Vanta", limit=40)
    md = customer_names(RENDERED, "https://vanta.example/customers", competitor="Vanta", limit=40)
    assert html == md == ["Acme", "Beta Corp", "Delta", "Gamma"]


async def test_our_own_fetcher_is_enough_and_olostep_is_not_called():
    browser = FakeBrowser(RENDERED)
    site = Site(pages={"/": HOME, "/customers": PAGE})

    pages = await reader(site, browser).pages(context(competitors=[RIVAL]))

    assert [(p.url, p.names) for p in pages] == [
        ("https://vanta.example/customers", ("Acme", "Beta Corp", "Delta", "Gamma"))
    ]
    assert browser.urls == []


async def test_a_page_that_needs_a_browser_is_read_once_by_olostep():
    thin = '<html><body><a href="/customers">Customers</a></body></html>'
    browser = FakeBrowser(RENDERED)
    site = Site(pages={"/": HOME, "/customers": thin})

    pages = await reader(site, browser).pages(context(competitors=[RIVAL]))

    assert browser.urls == ["https://vanta.example/customers"]
    assert pages[0].names == ("Acme", "Beta Corp", "Delta", "Gamma")


async def test_a_home_page_with_no_customers_link_is_read_once_by_olostep():
    browser = FakeBrowser("[Customers](/customers)")
    site = Site(pages={"/": "<html><body>Home</body></html>", "/customers": PAGE})

    pages = await reader(site, browser).pages(context(competitors=[RIVAL]))

    assert browser.urls == ["https://vanta.example"]
    assert pages and pages[0].url == "https://vanta.example/customers"


async def test_a_page_the_site_refused_never_goes_to_olostep():
    browser, client = FakeBrowser(RENDERED), FakeClient()
    site = Site(robots="User-agent: *\nDisallow: /customers", pages={"/": HOME, "/customers": PAGE})

    pages = await reader(site, browser, client).pages(context(competitors=[RIVAL]))

    assert pages == [] and browser.urls == []


async def test_a_dead_site_is_not_read_or_searched():
    browser, client = FakeBrowser(RENDERED), FakeClient()

    pages = await reader(Site(), browser, client).pages(context(competitors=[RIVAL]))

    assert pages == [] and browser.urls == [] and client.queries == []


async def test_the_fixed_search_accepts_only_the_competitors_own_customers_page():
    client = FakeClient(
        [
            SearchHit("https://review-site.example/vanta/customers", "x", "x"),
            SearchHit("https://vanta.example/pricing", "x", "x"),
            SearchHit("https://vanta.example/customers", "x", "x"),
        ]
    )
    browser = FakeBrowser()
    site = Site(pages={"/": "<html><body>Home</body></html>", "/customers": PAGE})

    pages = await reader(site, browser, client).pages(context(competitors=[RIVAL]))

    assert client.queries == ["Vanta customers case studies"]
    assert pages and pages[0].url == "https://vanta.example/customers"


async def test_a_search_that_finds_only_other_domains_gives_nothing():
    client = FakeClient([SearchHit("https://review-site.example/vanta/customers", "x", "x")])
    site = Site(pages={"/": "<html><body>Home</body></html>"})

    assert await reader(site, FakeBrowser(), client).pages(context(competitors=[RIVAL])) == []


class Broken:
    async def results(self, context):
        raise RuntimeError("down")


class Asked:
    """Remembers what the one model call was given."""

    def __init__(self) -> None:
        self.data = ""

    async def generate_structured(self, *, system_prompt, source_data, schema):
        from app.domain.llm import LLMStructuredResult

        self.data = source_data
        return LLMStructuredResult(
            value=schema.model_validate({"companies": []}),
            provider="f",
            model="f",
            input_tokens=1,
            output_tokens=1,
            latency_ms=1,
        )


async def test_one_part_crashing_leaves_the_other():
    site = Site(pages={"/": HOME, "/customers": PAGE})
    model = Asked()
    named = NamedLeads(Broken(), reader(site), model)

    await named.find(context(competitors=[RIVAL]))

    assert named.failed is True
    assert "Beta Corp" in model.data
