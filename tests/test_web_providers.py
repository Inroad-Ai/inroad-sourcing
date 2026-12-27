"""Firecrawl and Tavily clients: the documented requests, their answers read
into the shared shapes, and their error codes mapped to the shared errors."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from app.domain.web_provider import (
    WebAuthError,
    WebCallBudget,
    WebOutOfCredits,
    WebRejected,
)
from app.net.containment import HostContainedTransport
from app.net.firecrawl import FirecrawlClient
from app.net.tavily import TavilyClient
from tests.mock_transport import StreamingMockTransport, streaming_response

pytestmark = pytest.mark.asyncio

KEY = "provider-key-not-real"


class Api:
    def __init__(self, host: str, *replies: httpx.Response) -> None:
        self.host = host
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        return streaming_response(reply.status_code, content=reply.content, headers=reply.headers)

    def transport(self) -> HostContainedTransport:
        return HostContainedTransport(
            {self.host}, inner_factory=lambda: StreamingMockTransport(self)
        )

    def body(self, index: int = 0) -> dict:
        return json.loads(self.requests[index].content)


async def _no_sleep(seconds: float) -> None:
    return None


def firecrawl(api: Api, budget: WebCallBudget | None = None) -> FirecrawlClient:
    return FirecrawlClient(
        api_key=KEY,
        base_url="https://api.firecrawl.dev/v2",
        budget=budget or WebCallBudget(5),
        transport=api.transport(),
        sleep=_no_sleep,
    )


def tavily(api: Api, budget: WebCallBudget | None = None) -> TavilyClient:
    return TavilyClient(
        api_key=KEY,
        base_url="https://api.tavily.com",
        budget=budget or WebCallBudget(5),
        transport=api.transport(),
        sleep=_no_sleep,
    )


FIRECRAWL = "api.firecrawl.dev"
TAVILY = "api.tavily.com"


async def test_firecrawl_scrape_sends_the_documented_request_and_reads_markdown():
    api = Api(
        FIRECRAWL, httpx.Response(200, json={"success": True, "data": {"markdown": "# Acme"}})
    )
    client = firecrawl(api)

    assert await client.scrape("https://acme.example/") == "# Acme"
    await client.aclose()

    [request] = api.requests
    assert str(request.url) == "https://api.firecrawl.dev/v2/scrape"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert api.body() == {"url": "https://acme.example/", "formats": ["markdown"]}


async def test_firecrawl_search_reads_web_results_without_page_content():
    reply = {
        "success": True,
        "data": {
            "web": [
                {"url": "https://a.example/", "title": "A", "description": "About A"},
                {"title": "no url"},
                {"url": "https://b.example/", "title": "  "},
            ]
        },
    }
    api = Api(FIRECRAWL, httpx.Response(200, json=reply))
    client = firecrawl(api)

    hits = await client.search("clinic software")
    await client.aclose()

    assert [(h.url, h.title, h.description) for h in hits] == [
        ("https://a.example/", "A", "About A"),
        ("https://b.example/", None, None),
    ]
    assert api.body() == {"query": "clinic software", "limit": 10}
    assert "scrapeOptions" not in api.body()


async def test_firecrawl_out_of_credits_is_this_keys_problem_only():
    api = Api(FIRECRAWL, httpx.Response(402, json={"success": False}))
    with pytest.raises(WebOutOfCredits, match="http_402"):
        await firecrawl(api).search("acme")


async def test_firecrawl_403_is_about_the_page_not_the_key():
    api = Api(FIRECRAWL, httpx.Response(403), httpx.Response(401))
    client = firecrawl(api)
    with pytest.raises(WebRejected, match="http_403"):
        await client.scrape("https://acme.example/")
    with pytest.raises(WebAuthError, match="http_401"):
        await client.scrape("https://acme.example/")
    await client.aclose()


async def test_firecrawl_an_empty_or_failed_scrape_is_rejected():
    api = Api(
        FIRECRAWL,
        httpx.Response(200, json={"success": True, "data": {"markdown": "  "}}),
        httpx.Response(200, json={"success": False, "data": {"markdown": "# x"}}),
    )
    client = firecrawl(api)
    for _ in range(2):
        with pytest.raises(WebRejected):
            await client.scrape("https://acme.example/")
    await client.aclose()


async def test_tavily_search_sends_the_documented_request_and_reads_results():
    reply = {
        "results": [
            {"url": "https://a.example/", "title": "A", "content": "About A", "score": 0.9},
            {"url": 3},
        ]
    }
    api = Api(TAVILY, httpx.Response(200, json=reply))
    client = tavily(api)

    hits = await client.search("clinic software")
    await client.aclose()

    assert [(h.url, h.title, h.description) for h in hits] == [
        ("https://a.example/", "A", "About A")
    ]
    [request] = api.requests
    assert str(request.url) == "https://api.tavily.com/search"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    assert api.body() == {"query": "clinic software", "max_results": 10}


@pytest.mark.parametrize("status", [432, 433])
async def test_tavily_plan_limits_mean_out_of_credits(status):
    api = Api(TAVILY, httpx.Response(status, json={"detail": {"error": "limit"}}))
    with pytest.raises(WebOutOfCredits, match=f"http_{status}"):
        await tavily(api).search("acme")


async def test_tavily_a_bad_key_is_an_auth_error():
    api = Api(TAVILY, httpx.Response(401))
    with pytest.raises(WebAuthError):
        await tavily(api).search("acme")


async def test_tavily_never_reads_pages():
    api = Api(TAVILY)
    client = tavily(api)
    assert (client.can_search, client.can_read) == (True, False)
    with pytest.raises(WebRejected):
        await client.scrape("https://acme.example/")
    assert api.requests == []
    await client.aclose()


async def test_a_rate_limit_is_retried_once_and_both_attempts_are_billed():
    api = Api(
        TAVILY,
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(200, json={"results": []}),
    )
    budget = WebCallBudget(5)
    assert await tavily(api, budget).search("acme") == []
    assert budget.calls == 2


async def test_each_client_reaches_only_its_own_host():
    for client, host in (
        (
            FirecrawlClient(
                api_key=KEY, base_url="https://api.firecrawl.dev/v2", budget=WebCallBudget(1)
            ),
            FIRECRAWL,
        ),
        (
            TavilyClient(api_key=KEY, base_url="https://api.tavily.com", budget=WebCallBudget(1)),
            TAVILY,
        ),
    ):
        transport = client._http._http._transport
        assert isinstance(transport, HostContainedTransport)
        assert transport.allowed_hosts == frozenset({host})
        await client.aclose()


async def test_only_https_and_a_key_are_accepted():
    with pytest.raises(WebAuthError):
        FirecrawlClient(
            api_key="", base_url="https://api.firecrawl.dev/v2", budget=WebCallBudget(1)
        )
    with pytest.raises(WebRejected):
        TavilyClient(api_key=KEY, base_url="http://api.tavily.com", budget=WebCallBudget(1))


async def test_the_key_and_bodies_never_reach_the_logs(caplog):
    caplog.set_level(logging.DEBUG)
    api = Api(
        FIRECRAWL, httpx.Response(200, json={"success": True, "data": {"markdown": "secret page"}})
    )
    client = firecrawl(api)
    await client.scrape("https://acme.example/")
    await client.aclose()

    assert KEY not in caplog.text and "secret page" not in caplog.text
    [record] = [r for r in caplog.records if r.getMessage() == "web.call"]
    assert record.extra_fields["provider"] == "firecrawl"
    assert record.extra_fields["key"] != KEY
