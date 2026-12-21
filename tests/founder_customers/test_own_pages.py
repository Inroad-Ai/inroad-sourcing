"""The shared page reader: what it read, what the site refused, what failed."""

from __future__ import annotations

import httpx

from app.net.fetcher import SafeFetcher
from app.pipelines.founder_customers.shared.own_pages import READ_POLICY, OwnPages
from tests.founder_customers.test_research import Site
from tests.mock_transport import StreamingMockTransport, streaming_response


async def read(handler, url: str):
    pages = OwnPages(SafeFetcher(READ_POLICY, transport=StreamingMockTransport(handler)))
    try:
        return await pages.read(url)
    finally:
        await pages.aclose()


async def test_a_page_is_read():
    site = Site(pages={"/": "<html><body>Hello</body></html>"})
    page = await read(site.handle, "https://acme.example/")
    assert page.outcome == "read"
    assert page.html is not None and "Hello" in page.html


async def test_robots_txt_refuses_the_page_before_it_is_asked_for():
    site = Site(robots="User-agent: *\nDisallow: /customers", pages={"/customers": "<p>x</p>"})
    page = await read(site.handle, "https://acme.example/customers")
    assert (page.outcome, page.html) == ("refused", None)
    assert "/customers" not in site.paths


async def test_a_403_is_a_refusal():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return streaming_response(404, content=b"", headers={"content-type": "text/plain"})
        return streaming_response(403, content=b"", headers={"content-type": "text/html"})

    page = await read(handler, "https://acme.example/")
    assert page.outcome == "refused"


async def test_a_dead_site_failed():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    page = await read(handler, "https://acme.example/")
    assert (page.outcome, page.html) == ("failed", None)


async def test_robots_txt_is_asked_for_once_per_site():
    site = Site(pages={"/": "<p>a</p>", "/about": "<p>b</p>"})
    pages = OwnPages(SafeFetcher(READ_POLICY, transport=StreamingMockTransport(site.handle)))
    try:
        await pages.read("https://acme.example/")
        await pages.read("https://acme.example/about")
    finally:
        await pages.aclose()
    assert site.paths.count("/robots.txt") == 1
