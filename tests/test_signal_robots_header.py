"""X-Robots-Tag (Stage 3 safety check 2): the header is exposed by
SafeFetcher, parsed per crawler, combined with the page's meta directives
(the restriction wins either way), and honoured for articles, listing pages
and feeds."""

from __future__ import annotations

import pytest

from app.domain.budget import SignalBudget
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY
from app.domain.signals import SignalProvider
from app.net.fetcher import SafeFetcher
from app.signals.robots_directives import from_header
from tests.first_party_site import ROOT, days_ago, page, rss
from tests.mock_transport import StreamingMockTransport, streaming_response
from tests.test_first_party_provider import Clock, collect, standard_site

NEW_CTO = f"{ROOT}/blog/new-cto"
CTO_BODY = "<p>We have appointed Sam Lee as CFO.</p>"


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (["noindex"], {"noindex"}),
        (["noindex, nofollow"], {"noindex", "nofollow"}),
        (["NOARCHIVE"], {"noarchive"}),
        (["googlebot: noindex"], set()),  # another crawler's
        (["IntroleeSourcingBot: nosnippet"], {"nosnippet"}),  # ours
        (["introleesourcingbot: noindex, nofollow"], {"noindex", "nofollow"}),
        (["unavailable_after: 25 Jun 2030 15:00:00 PST"], {"unavailable_after"}),
        (["max-snippet: 0, noarchive"], {"max-snippet", "noarchive"}),
        (["googlebot: noindex", "noarchive"], {"noarchive"}),  # several headers
        ([], set()),
        ([""], set()),
    ],
)
def test_header_parsing(values, expected):
    assert from_header(values) == expected


async def test_safe_fetcher_exposes_every_x_robots_tag_value():
    transport = StreamingMockTransport(
        lambda _r: streaming_response(
            200,
            content=b"<html></html>",
            headers=[
                ("content-type", "text/html"),
                ("x-robots-tag", "googlebot: noindex"),
                ("x-robots-tag", "noarchive"),
            ],
        )
    )
    fetcher = SafeFetcher(DEFAULT_SIGNAL_POLICY.fetch, transport=transport)
    budget = SignalBudget(DEFAULT_SIGNAL_POLICY, clock=Clock())
    try:
        response = await fetcher.fetch(
            f"{ROOT}/a", budget=budget.scope(SignalProvider.FIRST_PARTY, "acme.test")
        )
    finally:
        await fetcher.aclose()
    assert response.robots_tags == ("googlebot: noindex", "noarchive")


def _cto_page(head: str = "") -> str:
    return page(title="New CFO", body=CTO_BODY, head=head, published="2026-10-15T09:00:00Z")


def _observed(batch) -> set[str]:
    return {item.source.normalized_url for item in batch.items}


@pytest.mark.parametrize(
    ("meta", "header", "skipped"),
    [
        ('<meta name="robots" content="index, follow">', ("noarchive",), True),  # header wins
        ('<meta name="robots" content="noindex">', ("index",), True),  # meta wins
        ("", ("googlebot: noindex",), False),  # not addressed to us
        ("", ("IntroleeSourcingBot: nosnippet",), True),
        ("", (), False),
    ],
)
async def test_conflicting_page_and_header_directives_resolve_to_the_restriction(
    meta, header, skipped
):
    site = standard_site().html(NEW_CTO, _cto_page(meta), robots_tags=header)
    batch, _ = await collect(site)
    assert (NEW_CTO not in _observed(batch)) is skipped
    assert batch.stats.items_skipped_by_directive == (1 if skipped else 0)


async def test_a_nofollow_listing_page_yields_no_article_links():
    site = standard_site().html(
        f"{ROOT}/blog", page(body='<a href="/blog/new-cto">CTO</a>'), robots_tags=("nofollow",)
    )
    batch, _ = await collect(site)
    assert NEW_CTO not in site.hits


async def test_a_feed_that_forbids_archiving_contributes_no_entries():
    site = standard_site()
    site.feed(
        f"{ROOT}/feed.xml",
        rss(("We raised our Series B", f"{ROOT}/blog/series-b", days_ago(7), "We raised $40M.")),
        robots_tags=("noarchive",),
    )
    batch, _ = await collect(site)
    assert f"{ROOT}/blog/series-b" not in _observed(batch)
    assert batch.stats.items_skipped_by_directive == 1


async def test_a_nofollow_feed_never_has_its_entry_pages_fetched():
    site = standard_site()
    site.feed(
        f"{ROOT}/feed.xml",
        rss(("Undated post", f"{ROOT}/blog/undated", None, "We raised $40M.")),
        robots_tags=("nofollow",),
    )
    batch, _ = await collect(site)
    assert f"{ROOT}/blog/undated" not in site.hits
    assert f"{ROOT}/blog/undated" in _observed(batch)  # the entry itself is still used
