"""Olostep as sourcing's second acquisition provider, offline: the client
against httpx.MockTransport (nothing reaches the network), the pure gap
planner and hit filter, markdown normalization, and the augmentation step
with the real crawler, cleaner and extraction planner over an in-memory
site."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
import pytest

from app.core.settings import settings
from app.crawl.markdown_document import document_from_markdown, markdown_to_text
from app.crawl.source_gaps import SEARCH_GAPS, plan_actions, select_hits
from app.db.crawl_result import from_summary_dict, to_summary_dict
from app.domain.extraction import ExtractorType
from app.domain.olostep import (
    DEFAULT_OLOSTEP_POLICY,
    OlostepAuthError,
    OlostepBudgetExceeded,
    OlostepCallBudget,
    OlostepOperation,
    OlostepRejected,
    OlostepUnavailable,
    SearchHit,
)
from app.domain.research_limits import DEFAULT_RESEARCH_LIMITS, ResearchLimits
from app.domain.website_crawl import (
    DEFAULT_CRAWL_POLICY,
    CleanDocument,
    CrawlStats,
    WebsiteCrawlResult,
)
from app.domain.website_discovery import (
    DiscoveryStats,
    PageType,
    WebsiteDiscoveryResult,
)
from app.extraction.planner import plan_tasks
from app.jobs import research_company as research_job
from app.net.containment import HostContainedTransport
from app.net.olostep import OlostepClient
from app.services.source_augmentation import SourceAugmentationService, cache_key
from scripts import run_one_research_job as runner
from tests.mock_transport import StreamingMockTransport, streaming_response

pytestmark = pytest.mark.asyncio

KEY = "olostep-key-not-real"
OLOSTEP = "https://api.olostep.com/v1"
TEXT = "Acme builds payment software for clinics. " * 20  # well past the thin floor


# --- the client --------------------------------------------------------


class Api:
    """A scripted Olostep API behind the same containment the real client uses."""

    def __init__(self, *replies: httpx.Response) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        return streaming_response(reply.status_code, content=reply.content, headers=reply.headers)

    def client(self, budget: OlostepCallBudget, **kwargs) -> OlostepClient:
        self.slept: list[float] = []

        async def no_sleep(seconds: float) -> None:
            self.slept.append(seconds)

        transport = HostContainedTransport(
            {"api.olostep.com"}, inner_factory=lambda: StreamingMockTransport(self)
        )
        return OlostepClient(
            api_key=KEY,
            base_url=OLOSTEP,
            budget=budget,
            transport=transport,
            sleep=no_sleep,
            **kwargs,
        )


def scrape_reply(markdown: str) -> httpx.Response:
    return httpx.Response(200, json={"result": {"markdown_content": markdown}})


def search_reply(*urls: str) -> httpx.Response:
    links = [{"url": url, "title": url.rsplit("/", 1)[-1]} for url in urls]
    return httpx.Response(200, json={"result": {"json_content": json.dumps({"links": links})}})


async def test_scrape_sends_the_documented_request():
    api = Api(scrape_reply("# Acme\nWe build things."))
    client = api.client(OlostepCallBudget(4))

    markdown = await client.scrape("https://acme.com/")
    await client.aclose()

    assert markdown == "# Acme\nWe build things."
    [request] = api.requests
    assert (request.method, str(request.url)) == ("POST", f"{OLOSTEP}/scrapes")
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert json.loads(request.content) == {
        "url_to_scrape": "https://acme.com/",
        "formats": ["markdown"],
    }


async def test_search_parses_the_json_string_result():
    api = Api(search_reply("https://acme.com/careers", "https://acme.com/about"))
    client = api.client(OlostepCallBudget(4))

    hits = await client.search("site:acme.com careers")
    await client.aclose()

    assert [hit.url for hit in hits] == ["https://acme.com/careers", "https://acme.com/about"]
    assert json.loads(api.requests[0].content) == {"query": "site:acme.com careers"}


async def test_search_reads_the_documented_links_field():
    reply = httpx.Response(
        200,
        json={
            "result": {
                "json_content": None,
                "json_hosted_url": "https://files.olostep.test/search.json",
                "links": [
                    {"url": "https://jobs.lever.co/acme/1", "title": "Backend Engineer"},
                    {"url": "https://jobs.lever.co/acme/2", "description": "Platform"},
                    {"title": "no url, dropped"},
                ],
            }
        },
    )
    api = Api(reply)
    client = api.client(OlostepCallBudget(4))

    hits = await client.search("backend engineer")
    await client.aclose()

    assert [hit.url for hit in hits] == [
        "https://jobs.lever.co/acme/1",
        "https://jobs.lever.co/acme/2",
    ]
    assert hits[0].title == "Backend Engineer"
    assert hits[1].description == "Platform"


async def test_a_search_with_no_links_and_no_content_has_no_hits():
    api = Api(httpx.Response(200, json={"result": {"json_content": None, "links": []}}))
    client = api.client(OlostepCallBudget(4))

    assert await client.search("nothing") == []
    await client.aclose()


async def test_a_gateway_timeout_is_not_retried_and_costs_one_call():
    timeout = httpx.Response(
        504,
        json={"code": "upstream_timeout", "detail": "The search provider timed out. Retry later."},
    )
    api = Api(timeout, search_reply("https://acme.com/never-read"))
    budget = OlostepCallBudget(8)
    client = api.client(budget)

    with pytest.raises(OlostepUnavailable):
        await client.search("backend engineer")
    await client.aclose()

    assert (len(api.requests), budget.calls) == (1, 1)


async def test_a_spent_budget_sends_nothing():
    api = Api(scrape_reply("x"))
    client = api.client(OlostepCallBudget(0))

    with pytest.raises(OlostepBudgetExceeded):
        await client.scrape("https://acme.com/")
    await client.aclose()

    assert api.requests == []


async def test_a_rate_limit_is_retried_once_and_both_attempts_are_billed():
    api = Api(httpx.Response(429), scrape_reply("ok"))
    budget = OlostepCallBudget(4)
    client = api.client(budget)

    assert await client.scrape("https://acme.com/") == "ok"
    await client.aclose()

    assert (len(api.requests), budget.calls) == (2, 2)


async def test_a_rate_limit_waits_as_long_as_olostep_asks_but_no_longer_than_ten_seconds():
    api = Api(httpx.Response(429, headers={"Retry-After": "4"}), scrape_reply("ok"))
    slow = Api(httpx.Response(429, headers={"Retry-After": "120"}), scrape_reply("ok"))

    for one in (api, slow):
        client = one.client(OlostepCallBudget(4))
        assert await client.scrape("https://acme.com/") == "ok"
        await client.aclose()

    assert api.slept == [4.0] and slow.slept == [10.0]


async def test_a_rate_limit_is_not_counted_as_an_outage():
    class Gate:
        failures = 0

        async def before_call(self) -> None:
            return None

        async def record_failure(self) -> None:
            self.failures += 1

        async def record_success(self) -> None:
            return None

        async def rate_limited(self, retry_after_seconds=None) -> None:
            return None

        async def release(self, lease) -> None:
            return None

    gate = Gate()
    api = Api(httpx.Response(429), scrape_reply("ok"))
    client = api.client(OlostepCallBudget(4), gate=gate)

    assert await client.scrape("https://acme.com/") == "ok"
    await client.aclose()

    assert gate.failures == 0


async def test_retries_stop_at_two_attempts():
    api = Api(httpx.Response(503), httpx.Response(503))
    budget = OlostepCallBudget(4)
    client = api.client(budget)

    with pytest.raises(OlostepUnavailable):
        await client.scrape("https://acme.com/")
    await client.aclose()

    assert budget.calls == 2


@pytest.mark.parametrize(("status", "error"), [(401, OlostepAuthError), (400, OlostepRejected)])
async def test_client_errors_are_not_retried(status, error):
    api = Api(httpx.Response(status, json={"error": "secret detail"}))
    budget = OlostepCallBudget(4)
    client = api.client(budget)

    with pytest.raises(error) as raised:
        await client.scrape("https://acme.com/")
    await client.aclose()

    assert budget.calls == 1
    assert "secret detail" not in str(raised.value)


async def test_an_empty_scrape_is_rejected():
    api = Api(httpx.Response(200, json={"result": {"markdown_content": ""}}))
    client = api.client(OlostepCallBudget(4))
    with pytest.raises(OlostepRejected):
        await client.scrape("https://acme.com/")
    await client.aclose()


async def test_an_oversized_response_is_rejected():
    api = Api(httpx.Response(200, content=b"x" * (5 * 1024 * 1024)))
    client = api.client(OlostepCallBudget(4))
    with pytest.raises(OlostepRejected, match="too large"):
        await client.scrape("https://acme.com/")
    await client.aclose()


async def test_only_https_and_a_key_are_accepted():
    with pytest.raises(OlostepAuthError):
        OlostepClient(api_key="", base_url=OLOSTEP, budget=OlostepCallBudget(1))
    with pytest.raises(OlostepRejected):
        OlostepClient(
            api_key=KEY, base_url="http://api.olostep.com/v1", budget=OlostepCallBudget(1)
        )


async def test_the_default_transport_reaches_only_the_olostep_host():
    client = OlostepClient(api_key=KEY, base_url=OLOSTEP, budget=OlostepCallBudget(1))
    transport = client._http._http._transport
    await client.aclose()

    assert isinstance(transport, HostContainedTransport)
    assert transport.allowed_hosts == frozenset({"api.olostep.com"})


async def test_the_key_and_bodies_never_reach_the_logs(caplog):
    caplog.set_level(logging.DEBUG)
    api = Api(scrape_reply("private page text"))
    client = api.client(OlostepCallBudget(4))
    await client.scrape("https://acme.com/")
    await client.aclose()

    assert KEY not in caplog.text
    assert "private page text" not in caplog.text
    [record] = [r for r in caplog.records if r.getMessage() == "web.call"]
    assert record.extra_fields["provider"] == "olostep"
    assert record.extra_fields["operation"] == "scrapes"
    assert record.extra_fields["status_code"] == 200


# --- the gap planner and hit filter -------------------------------------


def doc(path: str, page_type: PageType, chars: int = len(TEXT), text: str | None = None):
    url = f"https://acme.com{path}"
    body = text if text is not None else (TEXT * 3)[:chars]
    return CleanDocument(
        url=url,
        final_url=url,
        normalized_url=url,
        canonical_url=None,
        page_type=page_type,
        depth=0,
        http_status=200,
        content_type="text/html",
        fetched_at=datetime.now(UTC),
        raw_size_bytes=len(body),
        etag=None,
        last_modified=None,
        raw_content_hash=f"raw-{path}",
        clean_content_hash=f"clean-{path}-{len(body)}",
        clean_text=body,
        clean_text_length=len(body),
        original_clean_text_length=len(body),
        truncated=False,
        title=None,
        description=None,
        language=None,
        parent_url=None,
    )


FULL_SITE = [
    doc("/", PageType.HOME),
    doc("/about", PageType.ABOUT),
    doc("/products", PageType.PRODUCTS),
    doc("/careers", PageType.CAREERS),
    doc("/leadership", PageType.LEADERSHIP),
]


async def test_a_well_crawled_site_needs_no_olostep():
    assert plan_actions(FULL_SITE, domain="acme.com", policy=DEFAULT_OLOSTEP_POLICY) == []


async def test_a_thin_homepage_is_rendered_first():
    docs = [doc("/", PageType.HOME, chars=40), *FULL_SITE[1:]]

    [action] = plan_actions(docs, domain="acme.com", policy=DEFAULT_OLOSTEP_POLICY)

    assert (action.operation, action.target) == (OlostepOperation.SCRAPE, "https://acme.com/")


async def test_a_thin_page_in_a_covered_category_is_left_alone():
    """Stripe's crawl: a 192-char job posting beside a readable /careers."""
    docs = [*FULL_SITE, doc("/careers/apply/abuse-investigator/1", PageType.CAREERS, chars=192)]

    assert plan_actions(docs, domain="acme.com", policy=DEFAULT_OLOSTEP_POLICY) == []


async def test_missing_categories_become_site_restricted_searches():
    docs = [doc("/", PageType.HOME), doc("/products", PageType.PRODUCTS)]

    actions = plan_actions(docs, domain="acme.com", policy=DEFAULT_OLOSTEP_POLICY)

    assert [(a.operation, a.target) for a in actions] == [
        (OlostepOperation.SEARCH, "site:acme.com about company"),
        (OlostepOperation.SEARCH, "site:acme.com careers jobs"),
    ]  # max_searches=2: leadership waits for a bigger budget


async def test_editorial_pages_neither_cover_a_gap_nor_count_as_thin():
    docs = [
        doc("/", PageType.HOME),
        doc("/products", PageType.PRODUCTS),
        doc("/careers", PageType.CAREERS),
        doc("/leadership", PageType.LEADERSHIP),
        # Stored as ABOUT by an old classifier, but it is an article.
        doc("/blog/about-our-team", PageType.ABOUT),
        doc("/blog/x", PageType.HOME, chars=10),
    ]

    actions = plan_actions(docs, domain="acme.com", policy=DEFAULT_OLOSTEP_POLICY)

    assert [a.target for a in actions] == ["site:acme.com about company"]


async def test_the_plan_never_exceeds_the_call_budget():
    docs = [doc("/", PageType.HOME, chars=10)]
    policy = replace(DEFAULT_OLOSTEP_POLICY, max_calls=2)

    actions = plan_actions(docs, domain="acme.com", policy=policy)

    assert len(actions) == 2
    assert actions[0].operation is OlostepOperation.SCRAPE
    assert plan_actions(docs, domain="acme.com", policy=replace(policy, max_calls=0)) == []


def careers_gap():
    return next(gap for gap in SEARCH_GAPS if gap.name == "careers")


async def test_only_on_domain_official_robots_allowed_hits_are_taken():
    hits = [
        SearchHit("https://other.com/careers"),
        SearchHit("https://jobs.acme.com/careers"),  # another subdomain
        SearchHit("https://acme.com/blog/careers-advice"),  # editorial
        SearchHit("https://acme.com/about"),  # wrong page type for this gap
        SearchHit("https://acme.com:8443/careers"),
        SearchHit("ftp://acme.com/careers"),
        SearchHit("https://acme.com/private/careers"),  # robots says no
        SearchHit("https://acme.com/careers"),  # already crawled
        SearchHit("https://www.acme.com/jobs"),
    ]
    known = {"https://acme.com/careers"}

    picked = select_hits(
        hits,
        gap=careers_gap(),
        domain="acme.com",
        known_urls=known,
        robots_allows=lambda path: not path.startswith("/private"),
        policy=DEFAULT_OLOSTEP_POLICY,
    )

    assert picked == [("https://www.acme.com/jobs", "https://www.acme.com/jobs", PageType.JOBS)]
    assert "https://www.acme.com/jobs" in known  # a later search won't take it again


# --- markdown normalization ---------------------------------------------


async def test_markdown_becomes_plain_text_with_link_text_kept():
    markdown = (
        "# Acme Payments\n\n![logo](https://cdn/x.png)\n"
        "We help **clinics** get paid. [Read more](https://acme.com/about)\n\n"
        "- Billing\n- Invoicing\n\n| a | b |\n|---|---|\n| 1 | 2 |"
    )

    text = markdown_to_text(markdown)

    assert text.splitlines()[:5] == [
        "Acme Payments",
        "We help clinics get paid. Read more",
        "Billing",
        "Invoicing",
        "a b",
    ]
    assert "https://" not in text and "**" not in text


async def test_a_markdown_document_records_its_provenance():
    fetched_at = datetime(2026, 10, 23, 12, tzinfo=UTC)

    document = document_from_markdown(
        url="https://acme.com/",
        normalized_url="https://acme.com/",
        page_type=PageType.HOME,
        markdown="# Acme\n" + TEXT,
        fetched_at=fetched_at,
        max_chars=100,
        operation=OlostepOperation.SCRAPE,
        reason="thin home page",
    )

    assert document.title == "Acme"
    assert document.truncated is True and document.clean_text_length == 100
    assert document.metadata == {
        "acquired_via": "olostep",
        "olostep_operation": "scrape",
        "olostep_reason": "thin home page",
        "acquired_at": fetched_at.isoformat(),
    }


# --- the augmentation step ----------------------------------------------


class FakeOlostep:
    def __init__(self, *, pages: dict[str, str] | None = None, hits: list[str] | None = None):
        self.pages = pages or {}
        self.hits = hits or []
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    async def scrape(self, url: str) -> str:
        self.calls.append(("scrape", url))
        if self.fail:
            raise OlostepUnavailable("http_503")
        return self.pages[url]

    async def search(self, query: str) -> list[SearchHit]:
        self.calls.append(("search", query))
        return [SearchHit(url) for url in self.hits]


class Site:
    def __init__(self, routes: dict[str, tuple[int, str, bytes]]) -> None:
        self.routes = routes
        self.seen: list[str] = []

    def transport(self):
        def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request.url.path)
            status, ctype, body = self.routes.get(
                request.url.path, (404, "text/plain", b"not found")
            )
            return streaming_response(status, content=body, headers={"content-type": ctype})

        return HostContainedTransport(
            {"acme.com", "www.acme.com"}, inner_factory=lambda: StreamingMockTransport(handler)
        )


def html(text: str) -> tuple[int, str, bytes]:
    return (200, "text/html; charset=utf-8", f"<html><body><p>{text}</p></body></html>".encode())


ROBOTS = (200, "text/plain", b"User-agent: *\nDisallow: /private\n")


def discovery() -> WebsiteDiscoveryResult:
    return WebsiteDiscoveryResult(
        domain="acme.com",
        root_url="https://acme.com",
        pages=[],
        discovered_at=datetime.now(UTC),
        stats=DiscoveryStats(),
        warnings=[],
    )


def crawl_of(*docs: CleanDocument) -> WebsiteCrawlResult:
    now = datetime.now(UTC)
    return WebsiteCrawlResult(
        domain="acme.com",
        root_url="https://acme.com",
        documents=list(docs),
        started_at=now,
        completed_at=now,
        stats=CrawlStats(),
        warnings=[],
    )


class MemoryCache:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ttl_seconds: int) -> None:
        assert ttl_seconds == DEFAULT_OLOSTEP_POLICY.cache_ttl_seconds
        self.data[key] = value


def service(olostep, site: Site, *, budget: OlostepCallBudget | None = None, cache=None):
    return SourceAugmentationService(
        olostep=olostep,
        crawl_policy=DEFAULT_CRAWL_POLICY,
        transport=site.transport(),
        cache=cache,
        budget=budget,
    )


async def test_a_js_rendered_homepage_is_replaced_by_its_rendered_text():
    site = Site({"/robots.txt": ROBOTS})
    olostep = FakeOlostep(pages={"https://acme.com/": "# Acme\n" + TEXT})
    thin_home = doc("/", PageType.HOME, text="Loading...")
    crawl = crawl_of(thin_home, *FULL_SITE[1:])

    result = await service(olostep, site).augment(discovery(), crawl)

    home = result.documents[0]
    assert home.normalized_url == "https://acme.com/"
    assert home.metadata["acquired_via"] == "olostep"
    assert home.clean_text_length > 200
    assert olostep.calls == [("scrape", "https://acme.com/")]
    assert result.augmentation["documents_replaced"] == 1
    assert len(result.documents) == len(crawl.documents)  # replaced, not duplicated


async def test_a_missing_careers_page_is_found_by_search_and_fetched_first_party():
    site = Site({"/robots.txt": ROBOTS, "/careers": html("Join us. " + TEXT)})
    olostep = FakeOlostep(
        hits=[
            "https://other.com/careers",
            "https://acme.com/blog/careers-advice",
            "https://acme.com/careers",
        ]
    )
    crawl = crawl_of(*[d for d in FULL_SITE if d.page_type is not PageType.CAREERS])

    result = await service(olostep, site).augment(discovery(), crawl)

    added = result.documents[-1]
    assert added.normalized_url == "https://acme.com/careers"
    assert added.page_type is PageType.CAREERS
    # The crawler fetched it; Olostep only found it.
    assert added.metadata["acquired_via"] == "crawler"
    assert added.metadata["discovered_via"] == "olostep_search"
    assert olostep.calls == [("search", "site:acme.com careers jobs")]
    assert site.seen == ["/robots.txt", "/careers"]  # robots once, then the page


async def test_a_hit_the_crawler_cannot_read_is_rendered():
    site = Site({"/robots.txt": ROBOTS, "/careers": html("...")})
    olostep = FakeOlostep(
        hits=["https://acme.com/careers"],
        pages={"https://acme.com/careers": "# Careers\n" + TEXT},
    )
    crawl = crawl_of(*[d for d in FULL_SITE if d.page_type is not PageType.CAREERS])

    result = await service(olostep, site).augment(discovery(), crawl)

    assert result.documents[-1].metadata["acquired_via"] == "olostep"
    assert olostep.calls == [
        ("search", "site:acme.com careers jobs"),
        ("scrape", "https://acme.com/careers"),
    ]


async def test_robots_disallowed_pages_are_never_sent_to_olostep():
    site = Site({"/robots.txt": ROBOTS})
    olostep = FakeOlostep(pages={"https://acme.com/private/about": TEXT})
    thin = doc("/private/about", PageType.ABOUT, text="...")
    crawl = crawl_of(FULL_SITE[0], thin, *FULL_SITE[2:])

    result = await service(olostep, site).augment(discovery(), crawl)

    assert ("scrape", "https://acme.com/private/about") not in olostep.calls
    assert any(r.startswith("robots:") for r in result.augmentation["refused"])


async def test_content_already_collected_is_not_added_twice():
    site = Site({"/robots.txt": ROBOTS, "/jobs": html(TEXT)})
    existing = doc("/", PageType.HOME)
    olostep = FakeOlostep(hits=["https://acme.com/jobs"])
    crawl = crawl_of(existing, *[d for d in FULL_SITE[1:] if d.page_type is not PageType.CAREERS])
    # The page the search finds has the same text as a page we already have.
    first = await service(olostep, site).augment(discovery(), crawl)
    duplicate_hash = first.documents[-1].clean_content_hash
    crawl2 = crawl_of(
        replace(existing, clean_content_hash=duplicate_hash),
        *[d for d in FULL_SITE[1:] if d.page_type is not PageType.CAREERS],
    )
    second = await service(FakeOlostep(hits=["https://acme.com/jobs"]), site).augment(
        discovery(), crawl2
    )

    assert second.augmentation["duplicates_skipped"] == 1
    assert len(second.documents) == len(crawl2.documents)


async def test_the_run_budget_stops_further_actions():
    site = Site({"/robots.txt": ROBOTS})

    class Budgeted(FakeOlostep):
        async def scrape(self, url):
            raise OlostepBudgetExceeded("spent")

    thin_home = doc("/", PageType.HOME, text="...")
    result = await service(Budgeted(), site).augment(discovery(), crawl_of(thin_home))

    assert result.augmentation["refused"][0].startswith("budget:")
    assert result.documents == [thin_home]


async def test_an_olostep_failure_never_fails_the_run():
    site = Site({"/robots.txt": ROBOTS})
    olostep = FakeOlostep()
    olostep.fail = True
    thin_home = doc("/", PageType.HOME, text="...")

    result = await service(olostep, site).augment(discovery(), crawl_of(thin_home, *FULL_SITE[1:]))

    assert result.augmentation["failures"] == 1
    assert result.documents[0] is thin_home  # the crawl's documents stand


async def test_cached_results_are_reused_without_a_call():
    site = Site({"/robots.txt": ROBOTS})
    cache = MemoryCache()
    cache.data[cache_key(OlostepOperation.SCRAPE, "https://acme.com/")] = "# Acme\n" + TEXT
    olostep = FakeOlostep()
    thin_home = doc("/", PageType.HOME, text="...")

    result = await service(olostep, site, cache=cache).augment(
        discovery(), crawl_of(thin_home, *FULL_SITE[1:])
    )

    assert olostep.calls == []
    assert result.augmentation["cache_hits"] == 1
    assert result.documents[0].metadata["acquired_via"] == "olostep"


async def test_an_unreadable_cached_search_is_a_miss_not_a_failed_run():
    site = Site({"/robots.txt": ROBOTS})
    cache = MemoryCache()
    cache.data[cache_key(OlostepOperation.SEARCH, "site:acme.com careers jobs")] = "{not json"
    olostep = FakeOlostep()
    crawl = crawl_of(*[d for d in FULL_SITE if d.page_type is not PageType.CAREERS])

    result = await service(olostep, site, cache=cache).augment(discovery(), crawl)

    assert olostep.calls == [("search", "site:acme.com careers jobs")]
    assert result.augmentation["cache_hits"] == 0


async def test_fresh_results_are_cached_for_the_next_run():
    site = Site({"/robots.txt": ROBOTS})
    cache = MemoryCache()
    olostep = FakeOlostep(pages={"https://acme.com/": "# Acme\n" + TEXT})
    await service(olostep, site, cache=cache).augment(
        discovery(), crawl_of(doc("/", PageType.HOME, text="..."), *FULL_SITE[1:])
    )

    assert cache_key(OlostepOperation.SCRAPE, "https://acme.com/") in cache.data


async def test_a_well_crawled_site_costs_nothing_and_says_so():
    site = Site({"/robots.txt": ROBOTS})
    olostep = FakeOlostep()

    result = await service(olostep, site).augment(discovery(), crawl_of(*FULL_SITE))

    assert olostep.calls == [] and site.seen == []
    assert result.augmentation["gaps"] == []


async def test_rendered_pages_feed_the_real_extraction_planner():
    site = Site({"/robots.txt": ROBOTS})
    olostep = FakeOlostep(pages={"https://acme.com/": "# Acme\n" + TEXT})
    result = await service(olostep, site).augment(
        discovery(), crawl_of(doc("/", PageType.HOME, text="Loading..."))
    )
    ids = {d.normalized_url: uuid.uuid4() for d in result.documents}

    tasks, _ = plan_tasks(
        result.documents, document_ids=ids, policy=DEFAULT_RESEARCH_LIMITS.extraction
    )

    assert tasks and all(t.extractor_type is ExtractorType.COMPANY_PROFILE for t in tasks)
    assert {t.chunk.source_document_id for t in tasks} == {ids["https://acme.com/"]}


async def test_the_crawl_summary_keeps_the_usage_and_round_trips():
    crawl = replace(crawl_of(*FULL_SITE), augmentation={"provider": "olostep", "calls": 2})

    summary = to_summary_dict(crawl)

    assert summary["augmentation"] == {"provider": "olostep", "calls": 2}
    assert from_summary_dict(summary)["augmentation"] == {"provider": "olostep", "calls": 2}
    assert "augmentation" not in to_summary_dict(crawl_of(*FULL_SITE))


# --- configuration and the runner ---------------------------------------


async def test_olostep_is_off_by_default():
    assert type(settings).model_fields["olostep_collection_enabled"].default is False
    assert research_job.olostep_calls_for(DEFAULT_RESEARCH_LIMITS) == 0
    assert runner.TEST_LIMITS.olostep_max_calls == 0


async def test_the_setting_or_the_runner_grants_a_budget(monkeypatch):
    monkeypatch.setattr(settings, "olostep_collection_enabled", True)
    assert research_job.olostep_calls_for(DEFAULT_RESEARCH_LIMITS) == 4
    assert research_job.olostep_calls_for(ResearchLimits(olostep_max_calls=0)) == 0
    monkeypatch.setattr(settings, "olostep_collection_enabled", False)
    assert research_job.olostep_calls_for(ResearchLimits(olostep_max_calls=3)) == 3


async def test_no_key_means_no_olostep_and_no_failure(monkeypatch, caplog):
    from pydantic import SecretStr

    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(settings, "olostep_api_key", SecretStr(""))

    augmentation, client = research_job._olostep_augmentation(
        uuid.uuid4(), ResearchLimits(olostep_max_calls=3), None, None
    )

    assert (augmentation, client) == (None, None)
    assert "research.olostep_unavailable" in caplog.text


async def test_a_budget_and_key_build_a_contained_client(monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "olostep_api_key", SecretStr(KEY))

    augmentation, client = research_job._olostep_augmentation(
        uuid.uuid4(), ResearchLimits(olostep_max_calls=3), None, None
    )

    assert augmentation is not None and client is not None
    assert client.read_providers == ["olostep"]
    assert augmentation._policy.max_calls == 3
    await client.aclose()


def _runner_args(**overrides):
    from tests.test_one_research_job_runner import _args

    return _args(**overrides)


async def test_the_runner_caps_and_gates_olostep():
    from tests.test_one_research_job_runner import _good_facts

    facts = _good_facts()
    problems = runner.isolation_problems(facts, _runner_args(olostep_max_calls=3))
    assert any("OLOSTEP_API_KEY" in p for p in problems)
    problems = runner.isolation_problems(
        replace(facts, olostep_key_present=True), _runner_args(olostep_max_calls=9)
    )
    assert any("--olostep-max-calls" in p for p in problems)
    assert (
        runner.isolation_problems(
            replace(facts, olostep_key_present=True), _runner_args(olostep_max_calls=3)
        )
        == []
    )
    assert runner.limits_for("acme.com", olostep_max_calls=3).olostep_max_calls == 3
    with pytest.raises(ValueError):
        runner.limits_for("acme.com", olostep_max_calls=9)


async def test_limits_refuse_a_negative_olostep_budget():
    with pytest.raises(ValueError):
        ResearchLimits(olostep_max_calls=-1)


async def test_the_crawler_loads_robots_once_per_instance():
    from app.crawl.controlled_crawler import ControlledCrawler
    from app.domain.budget import CrawlBudget
    from app.net.fetcher import SafeFetcher

    site = Site({"/robots.txt": ROBOTS})
    fetcher = SafeFetcher(DEFAULT_CRAWL_POLICY, transport=site.transport())
    crawler = ControlledCrawler(
        policy=DEFAULT_CRAWL_POLICY,
        root_url="https://acme.com",
        root_hostname="acme.com",
        fetcher=fetcher,
        budget=CrawlBudget(DEFAULT_CRAWL_POLICY),
    )
    await crawler.crawl([])
    await crawler.crawl([])
    await fetcher.aclose()

    assert site.seen == ["/robots.txt"]
    assert crawler.robots.is_allowed("/private/x") is False
    assert urlsplit("https://acme.com/").path == "/"


async def test_tests_never_see_a_live_olostep_configuration():
    """conftest pins this whatever the local .env says: with the flag on and a
    real key, research-job tests would otherwise make billable calls."""
    assert settings.olostep_collection_enabled is False
    assert settings.olostep_api_key.get_secret_value() == ""
