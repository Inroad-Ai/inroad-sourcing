"""The first-party provider end to end against a scripted site
(tests/first_party_site.py): sources, robots, feeds, pages, classification,
outcomes, failure codes - and exact request accounting, including retries,
redirect hops and the discovery fallback."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.domain.budget import SignalBudget
from app.domain.signal_batch import RegisteredSource, SourceFoundVia, SourceRegistryKind
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY, FIRST_PARTY_LIMITS
from app.domain.signals import (
    ClaimSource,
    EvidenceCheck,
    SignalFailureCode,
    SignalProvider,
    SignalType,
    SourceKind,
)
from app.domain.website_discovery import DiscoveryFailureReason, DiscoveryFatalError, PageType
from app.services import first_party_signals
from app.services.first_party_signals import FirstPartyRequest, FirstPartySignalProvider
from tests.first_party_site import NOW, ROOT, Site, days_ago, discovery, page, rss
from tests.mock_transport import streaming_response

FEED_LINK = '<link rel="alternate" type="application/rss+xml" href="/feed.xml">'
FUNDING = "Today we announced our $40M Series B, led by Example Ventures."


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def standard_site() -> Site:
    """Homepage with a feed link, a feed, a blog listing with one article."""
    return (
        Site()
        .robots()
        .html(f"{ROOT}/", page(head=FEED_LINK))
        .feed(
            f"{ROOT}/feed.xml",
            rss(
                ("We raised our Series B", f"{ROOT}/blog/series-b", days_ago(7), FUNDING),
                ("Office party", f"{ROOT}/blog/party", days_ago(3), "Cake was had."),
                ("Partner news", "https://elsewhere.example/post", days_ago(2), "Off site."),
            ),
        )
        .html(
            f"{ROOT}/blog", page(body='<a href="/blog/new-cto">CTO</a><a href="/blog/page/2">2</a>')
        )
        .html(
            f"{ROOT}/blog/new-cto",
            page(
                title="Welcoming our new CTO",
                body=(
                    "<p>We're thrilled to welcome Jane Doe as our new Chief Technology Officer.</p>"
                ),
                published="2026-10-15T09:00:00Z",
            ),
        )
    )


async def collect(
    site: Site,
    request: FirstPartyRequest | None = None,
    *,
    policy=DEFAULT_SIGNAL_POLICY,
    discover=None,
):
    budget = SignalBudget(policy, clock=Clock())

    async def no_discovery(domain):
        raise AssertionError("discovery should not run")

    provider = FirstPartySignalProvider(
        policy=policy,
        transport=site.transport(),
        discover=discover or no_discovery,
        clock=lambda: NOW,
    )
    request = request or FirstPartyRequest(
        domain="acme.test", stored_discovery=discovery((f"{ROOT}/blog", PageType.BLOG))
    )
    batch = await provider.collect(request, budget)
    return batch, budget


def candidates(batch):
    return [candidate for item in batch.items for candidate in item.candidates]


# --- the happy path ---------------------------------------------------------------------------


async def test_feeds_listings_and_articles_become_one_batch():
    site = standard_site()
    batch, budget = await collect(site)

    assert batch.outcome is ProviderOutcome.SUCCEEDED, batch
    assert batch.provider is SignalProvider.FIRST_PARTY and batch.domain == "acme.test"
    found = {(c.signal_type, c.claim_subject) for c in candidates(batch)}
    assert found == {(SignalType.FUNDING, "series b"), (SignalType.LEADERSHIP_CHANGE, "Jane Doe")}
    for candidate in candidates(batch):
        assert candidate.claim_source is ClaimSource.COMPANY_STATEMENT
        expected = {
            SourceKind.WEB_PAGE: EvidenceCheck.EXCERPT_IN_FETCHED_PAGE,
            SourceKind.FEED_ITEM: EvidenceCheck.EXCERPT_IN_FETCHED_FEED,
        }[candidate.source.kind]
        assert candidate.evidence_check is expected
        assert candidate.identity.company_site == "acme.test"

    kinds = {item.source.normalized_url: item.source.kind for item in batch.items}
    assert kinds == {
        f"{ROOT}/blog/series-b": SourceKind.FEED_ITEM,
        f"{ROOT}/blog/party": SourceKind.FEED_ITEM,
        f"{ROOT}/blog/new-cto": SourceKind.WEB_PAGE,
    }
    completeness = {item.source.kind: item.classification_complete for item in batch.items}
    assert completeness == {SourceKind.FEED_ITEM: False, SourceKind.WEB_PAGE: True}

    funding = next(c for c in candidates(batch) if c.signal_type is SignalType.FUNDING)
    assert funding.event_date is not None and funding.event_date.start == days_ago(7).date()

    stats = batch.stats
    assert (stats.items_out_of_scope, stats.sources_found, stats.sources_read) == (1, 2, 2)
    assert stats.requests_made == budget.requests_made == len(site.hits)
    registry = {(s.normalized_url, s.kind, s.found_via) for s in batch.sources}
    assert registry == {
        (f"{ROOT}/feed.xml", SourceRegistryKind.FEED, SourceFoundVia.FEED_AUTODISCOVERY),
        (f"{ROOT}/blog", SourceRegistryKind.INDEX_PAGE, SourceFoundVia.STORED_DISCOVERY),
    }
    assert "/blog/page/2" not in " ".join(site.hits)  # pagination is not an article


async def test_article_bodies_never_leave_the_provider():
    secret = "SENTINEL-" + "z" * 400
    site = standard_site().html(
        f"{ROOT}/blog/new-cto",
        page(
            title="Welcoming our new CTO",
            body=f"<p>{secret}</p><p>We have appointed Sam Lee as CFO.</p>",
            published="2026-10-15T09:00:00Z",
        ),
    )
    batch, _ = await collect(site)
    assert "SENTINEL" not in repr(batch)
    for candidate in candidates(batch):
        assert all(len(excerpt.text) <= 300 for excerpt in candidate.evidence)


# --- request accounting ------------------------------------------------------------------------


async def test_every_request_is_charged_including_retries_and_redirect_hops():
    site = standard_site()
    site.sequence(
        f"{ROOT}/feed.xml",
        lambda _r: streaming_response(503),
        lambda _r: streaming_response(503),
        site.routes[f"{ROOT}/feed.xml"],  # type: ignore[list-item]
    )
    site.status(f"{ROOT}/blog", 301, location=f"{ROOT}/news")
    site.html(f"{ROOT}/news", page(body='<a href="/blog/new-cto">CTO</a>'))
    batch, budget = await collect(site)

    assert batch.outcome is ProviderOutcome.SUCCEEDED
    assert site.hits.count(f"{ROOT}/feed.xml") == 3  # two retries
    assert f"{ROOT}/news" in site.hits  # the redirect hop
    assert budget.requests_made == len(site.hits) == batch.stats.requests_made
    assert budget.requests_for_host("acme.test") == len(site.hits)


async def test_the_discovery_fallback_is_reserved_and_settled_inside_the_budget():
    site = standard_site()

    async def discover(domain):
        return discovery((f"{ROOT}/blog", PageType.BLOG), requests=5)

    batch, budget = await collect(site, FirstPartyRequest(domain="acme.test"), discover=discover)
    assert batch.outcome is ProviderOutcome.SUCCEEDED
    assert budget.requests_made == 5 + len(site.hits)
    assert {s.found_via for s in batch.sources} >= {SourceFoundVia.OWN_DISCOVERY}


async def test_a_failed_discovery_stays_fully_charged():
    async def discover(domain):
        raise DiscoveryFatalError(DiscoveryFailureReason.CONNECT_TIMEOUT, "down")

    site = Site().robots().html(f"{ROOT}/", page())
    batch, budget = await collect(site, FirstPartyRequest(domain="acme.test"), discover=discover)
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.TIMEOUT,
    )
    # The homepage and robots.txt come first; the reservation stays charged.
    assert site.hits == [f"{ROOT}/", f"{ROOT}/robots.txt"]
    assert budget.requests_made == 2 + DEFAULT_SIGNAL_POLICY.discovery_fallback.max_total_requests


async def test_running_out_of_budget_keeps_what_was_read():
    tight = replace(
        DEFAULT_SIGNAL_POLICY,
        providers={
            **DEFAULT_SIGNAL_POLICY.providers,
            SignalProvider.FIRST_PARTY: replace(
                FIRST_PARTY_LIMITS, max_requests=13, max_requests_per_host=13
            ),
        },
        discovery_fallback=replace(DEFAULT_SIGNAL_POLICY.discovery_fallback, max_total_requests=1),
    )
    site = standard_site()
    # robots + home + feed + listing = 4; then article fetches run dry.
    many = "".join(f'<a href="/blog/post-{i}">p</a>' for i in range(20))
    site.html(f"{ROOT}/blog", page(body=many))
    batch, budget = await collect(site, policy=tight)
    assert batch.outcome is ProviderOutcome.PARTIAL
    assert batch.failure_code is SignalFailureCode.BUDGET_EXHAUSTED
    assert budget.requests_made == 13 == len(site.hits)
    # the dated feed entries needed no fetch and were still observed
    assert {f"{ROOT}/blog/series-b", f"{ROOT}/blog/party"} <= {
        i.source.normalized_url for i in batch.items
    }


# --- robots -------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_an_unreachable_robots_txt_means_nothing_is_fetched(status):
    site = standard_site().robots(status=status)
    batch, _ = await collect(site)
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.ROBOTS_UNAVAILABLE,
    )
    # only the identity check (the current homepage) and robots.txt (retried on 5xx)
    assert set(site.hits) == {f"{ROOT}/", f"{ROOT}/robots.txt"}
    assert batch.items == () and batch.gone == ()


async def test_a_missing_robots_txt_means_no_rules():
    site = standard_site().robots(status=404)
    batch, _ = await collect(site)
    assert batch.outcome is ProviderOutcome.SUCCEEDED


async def test_a_robots_redirect_off_the_site_counts_as_unreachable():
    site = standard_site()
    site.status(f"{ROOT}/robots.txt", 301, location="https://evil.example/robots.txt")
    batch, _ = await collect(site)
    assert batch.failure_code is SignalFailureCode.ROBOTS_UNAVAILABLE
    assert "https://evil.example/robots.txt" not in site.hits


async def test_robots_disallowed_articles_are_not_fetched():
    site = standard_site().robots("User-agent: *\nDisallow: /blog/new-cto\n")
    batch, _ = await collect(site)
    assert f"{ROOT}/blog/new-cto" not in site.hits
    assert batch.stats.items_blocked_by_robots == 1


async def test_a_robots_disallowed_source_makes_the_run_partial():
    site = standard_site().robots("User-agent: *\nDisallow: /blog\n")
    batch, _ = await collect(site)
    assert batch.outcome is ProviderOutcome.PARTIAL
    assert batch.failure_code is SignalFailureCode.ROBOTS_DISALLOWED
    assert f"{ROOT}/blog" not in site.hits


async def test_meta_robots_noindex_pages_are_skipped_entirely():
    site = standard_site().html(
        f"{ROOT}/blog/new-cto",
        page(
            head='<meta name="robots" content="noindex">',
            body="<p>We have appointed Sam Lee as CFO.</p>",
            published="2026-10-15T09:00:00Z",
        ),
    )
    batch, _ = await collect(site)
    assert batch.stats.items_skipped_by_directive == 1
    assert f"{ROOT}/blog/new-cto" not in {i.source.normalized_url for i in batch.items}


# --- failures ------------------------------------------------------------------------------------


async def test_an_article_redirect_off_the_site_is_refused():
    site = standard_site().status(f"{ROOT}/blog/new-cto", 302, location="https://evil.example/x")
    batch, _ = await collect(site)
    assert batch.outcome is ProviderOutcome.PARTIAL
    assert batch.failure_code is SignalFailureCode.REDIRECT_REJECTED
    assert "https://evil.example/x" not in site.hits


async def test_a_removed_article_is_reported_gone():
    site = standard_site().status(f"{ROOT}/blog/new-cto", 410)
    batch, _ = await collect(site)
    (gone,) = batch.gone
    assert (gone.normalized_url, gone.status_code) == (f"{ROOT}/blog/new-cto", 410)
    assert batch.outcome is ProviderOutcome.SUCCEEDED


async def test_a_malformed_feed_makes_the_run_partial():
    site = standard_site().feed(f"{ROOT}/feed.xml", "<rss><channel><item>")
    batch, _ = await collect(site)
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.PARTIAL,
        SignalFailureCode.MALFORMED_CONTENT,
    )
    feed = next(s for s in batch.sources if s.kind is SourceRegistryKind.FEED)
    assert feed.fetch_outcome is SignalFailureCode.MALFORMED_CONTENT


async def test_an_oversized_response_is_refused():
    huge = "<p>" + "x" * (DEFAULT_SIGNAL_POLICY.fetch.max_response_bytes + 10) + "</p>"
    site = standard_site().html(f"{ROOT}/blog/new-cto", huge)
    batch, _ = await collect(site)
    assert batch.failure_code is SignalFailureCode.RESPONSE_TOO_LARGE


async def test_every_source_failing_is_a_failed_run_with_no_observations():
    site = Site().robots().status(f"{ROOT}/", 503).status(f"{ROOT}/blog", 500)
    batch, _ = await collect(site)
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.PROVIDER_UNAVAILABLE,
    )
    assert batch.items == ()


async def test_no_news_sources_at_all_is_no_sources_not_success():
    site = Site().robots().html(f"{ROOT}/", page())
    request = FirstPartyRequest(domain="acme.test", stored_discovery=discovery())
    batch, _ = await collect(site, request)
    assert batch.outcome is ProviderOutcome.NO_SOURCES
    assert batch.stats.sources_found == 0


async def test_an_http_only_site_is_refused():
    """https redirecting to plain http: host pinning needs https, so stop."""
    site = Site().status(f"{ROOT}/", 301, location="http://acme.test/")
    site.html("http://acme.test/", page())
    batch, _ = await collect(site)
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.REDIRECT_REJECTED,
    )
    assert site.hits == [f"{ROOT}/"]  # the http hop is never requested


async def test_a_bug_costs_the_provider_not_the_run(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("parser bug")

    monkeypatch.setattr(first_party_signals, "parse_article", boom)
    batch, _ = await collect(standard_site())
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.UNEXPECTED_ERROR,
    )


# --- scope and windows ---------------------------------------------------------------------------


async def test_old_entries_are_outside_the_lookback_window():
    site = standard_site().feed(
        f"{ROOT}/feed.xml",
        rss(("We raised our Series A", f"{ROOT}/blog/a", days_ago(800), FUNDING)),
    )
    batch, _ = await collect(site)
    assert batch.stats.items_out_of_window == 1
    assert f"{ROOT}/blog/a" not in {i.source.normalized_url for i in batch.items}


async def test_same_site_http_feed_links_are_read_over_https():
    """DESIGN section 6: same-site http:// links are fetched as https - never
    over plain http."""
    site = standard_site().html(
        f"{ROOT}/",
        page(
            head='<link rel="alternate" type="application/rss+xml" href="http://acme.test/feed.xml">'
        ),
    )
    batch, _ = await collect(site)
    assert "http://acme.test/feed.xml" not in site.hits
    assert f"{ROOT}/feed.xml" in site.hits
    assert any(s.kind is SourceRegistryKind.FEED for s in batch.sources)


async def test_an_undated_feed_entry_is_upgraded_to_its_page():
    site = standard_site().feed(
        f"{ROOT}/feed.xml", rss(("New CTO", f"{ROOT}/blog/new-cto", None, "See post."))
    )
    batch, _ = await collect(site)
    (item,) = [i for i in batch.items if i.source.normalized_url == f"{ROOT}/blog/new-cto"]
    assert item.source.kind is SourceKind.WEB_PAGE
    assert item.source.published_at is not None


async def test_mentions_are_counted_not_claimed():
    site = standard_site().feed(
        f"{ROOT}/feed.xml",
        rss(("Customer story", f"{ROOT}/blog/globex", days_ago(2), "Globex raises $10M Series A.")),
    )
    batch, _ = await collect(site)
    assert batch.stats.items_identity_not_established == 1
    assert all(c.signal_type is not SignalType.FUNDING for c in candidates(batch))


# --- registry -------------------------------------------------------------------------------------


async def test_registered_sources_skip_discovery_but_confirm_the_site_once():
    site = standard_site()
    registered = (
        RegisteredSource(f"{ROOT}/feed.xml", SourceRegistryKind.FEED, "acme.test", 0),
        RegisteredSource(f"{ROOT}/blog", SourceRegistryKind.INDEX_PAGE, "acme.test", 0),
    )
    batch, _ = await collect(site, FirstPartyRequest(domain="acme.test", registered=registered))
    assert batch.outcome is ProviderOutcome.SUCCEEDED
    assert site.hits.count(f"{ROOT}/") == 1  # identity check, reused for feed links
    assert {s.found_via for s in batch.sources} == {SourceFoundVia.REGISTRY}


async def test_unhealthy_registered_sources_are_tried_last():
    site = standard_site()
    registered = (
        RegisteredSource(f"{ROOT}/old-feed.xml", SourceRegistryKind.FEED, "acme.test", 5),
        RegisteredSource(f"{ROOT}/feed.xml", SourceRegistryKind.FEED, "acme.test", 0),
    )
    await collect(site, FirstPartyRequest(domain="acme.test", registered=registered))
    feeds = [hit for hit in site.hits if hit.endswith(".xml")]
    assert feeds[0] == f"{ROOT}/feed.xml"


async def test_same_site_http_links_are_fetched_over_https():
    site = standard_site().html(
        f"{ROOT}/blog", page(body='<a href="http://acme.test/blog/new-cto">CTO</a>')
    )
    batch, _ = await collect(site)
    assert f"{ROOT}/blog/new-cto" in site.hits
    assert "http://acme.test/blog/new-cto" not in site.hits


# --- evidence provenance (Stage 3 safety check 1) ----------------------------------------


async def test_feed_text_is_never_evidence_for_a_fetched_page():
    """An undated feed entry is upgraded to its page. The page has no title,
    so the feed's title may name the item - but must never be classified as
    page content."""
    site = standard_site().feed(
        f"{ROOT}/feed.xml",
        rss(("We raised our $40M Series B", f"{ROOT}/blog/quiet", None, "See the post.")),
    )
    site.html(
        f"{ROOT}/blog/quiet",
        "<html><head></head><body><article><p>Thanks for reading.</p></article></body></html>",
    )
    batch, _ = await collect(site)
    (item,) = [i for i in batch.items if i.source.normalized_url == f"{ROOT}/blog/quiet"]
    assert item.source.kind is SourceKind.WEB_PAGE
    assert item.source.title == "We raised our $40M Series B"  # a label, not evidence
    assert item.candidates == ()


# --- historical URLs are revalidated (Stage 3 safety check 3) ---------------------------


async def test_the_homepage_is_fetched_once_and_reused():
    site = standard_site()
    await collect(site)
    assert site.hits.count(f"{ROOT}/") == 1


async def test_a_domain_that_redirects_to_another_site_is_not_collected():
    """acme.test now redirects to another host - a rebrand, an acquirer, a
    blogging platform: which, a redirect cannot say. Nothing of the other
    site is read or attributed to acme.test, and the registry is unused."""
    site = (
        Site()
        .status(f"{ROOT}/", 301, location="https://newacme.test/")
        .html("https://newacme.test/", page(head=FEED_LINK))
        .robots()
    )
    site.routes["https://newacme.test/robots.txt"] = site.routes.pop(f"{ROOT}/robots.txt")
    site.feed(
        "https://newacme.test/feed.xml",
        rss(("We raised our Series B", "https://newacme.test/b", days_ago(2), FUNDING)),
    )
    registered = (RegisteredSource(f"{ROOT}/feed.xml", SourceRegistryKind.FEED, "acme.test", 0),)

    async def discover(domain):
        return discovery(root="https://newacme.test")

    batch, _ = await collect(
        site, FirstPartyRequest(domain="acme.test", registered=registered), discover=discover
    )
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.REDIRECT_REJECTED,
    )
    assert site.hits == [f"{ROOT}/"]
    assert batch.items == () and batch.company_identity is None


async def test_a_discovery_that_lands_on_another_site_is_not_used():
    site = Site().robots().html(f"{ROOT}/", page())

    async def discover(domain):
        return discovery((f"{ROOT}/blog", PageType.BLOG), root="https://newacme.test")

    batch, _ = await collect(site, FirstPartyRequest(domain="acme.test"), discover=discover)
    assert (batch.outcome, batch.failure_code) == (
        ProviderOutcome.FAILED,
        SignalFailureCode.REDIRECT_REJECTED,
    )


async def test_robots_txt_is_applied_to_every_redirect_hop():
    site = standard_site().robots("User-agent: *\nDisallow: /private\n")
    site.status(f"{ROOT}/blog", 301, location=f"{ROOT}/private/blog")
    site.html(f"{ROOT}/private/blog", page(body='<a href="/blog/new-cto">CTO</a>'))
    batch, _ = await collect(site)
    assert f"{ROOT}/private/blog" not in site.hits
    assert batch.stats.items_blocked_by_robots >= 1


async def test_the_other_www_variant_is_fetched_on_the_robots_host():
    """robots.txt is per host: only the host whose robots.txt was read is
    fetched; a same-site link to the www variant is moved to it."""
    site = standard_site().html(
        f"{ROOT}/blog", page(body='<a href="https://www.acme.test/blog/new-cto">CTO</a>')
    )
    await collect(site)
    assert not any(hit.startswith("https://www.acme.test") for hit in site.hits)
    assert f"{ROOT}/blog/new-cto" in site.hits


async def test_names_come_from_the_homepage_not_from_articles():
    """A partner story's JSON-LD names another company: that name must not
    become an alias or a GDELT query name."""
    partner = (
        '<script type="application/ld+json">'
        '{"@type": "Organization", "name": "Globex Corporation"}</script>'
    )
    site = standard_site().html(
        f"{ROOT}/blog/new-cto",
        page(title="Partner story", head=partner, body="Globex raises $40M."),
    )
    batch, _ = await collect(site)
    assert batch.company_identity is not None
    assert "Globex Corporation" not in batch.company_identity.names
    assert not any(
        c.signal_type is SignalType.FUNDING and "globex" in c.source.url for c in candidates(batch)
    )


async def test_tampered_registry_rows_are_never_fetched():
    site = standard_site()
    registered = (
        RegisteredSource("https://evil.example/feed.xml", SourceRegistryKind.FEED, "acme.test", 0),
        RegisteredSource(f"{ROOT}/feed.xml", SourceRegistryKind.FEED, "other.test", 0),
        RegisteredSource(f"{ROOT}/blog", SourceRegistryKind.INDEX_PAGE, "acme.test", 0),
    )
    await collect(site, FirstPartyRequest(domain="acme.test", registered=registered))
    assert "https://evil.example/feed.xml" not in site.hits
    assert f"{ROOT}/blog" in site.hits


async def test_a_stored_discovery_for_another_site_is_not_reused():
    site = standard_site()
    stale = discovery(("https://old.example/news", PageType.NEWS), root="https://old.example")

    async def discover(domain):
        return discovery((f"{ROOT}/blog", PageType.BLOG))

    batch, _ = await collect(
        site, FirstPartyRequest(domain="acme.test", stored_discovery=stale), discover=discover
    )
    assert not any("old.example" in hit for hit in site.hits)
    found_via = {s.found_via for s in batch.sources}
    assert SourceFoundVia.OWN_DISCOVERY in found_via
    assert SourceFoundVia.STORED_DISCOVERY not in found_via


async def test_stored_pages_off_the_current_site_are_dropped():
    site = standard_site()
    stored = discovery(
        (f"{ROOT}/blog", PageType.BLOG), ("https://evil.example/news", PageType.NEWS)
    )
    await collect(site, FirstPartyRequest(domain="acme.test", stored_discovery=stored))
    assert not any("evil.example" in hit for hit in site.hits)


async def test_registry_urls_are_robots_checked_now():
    site = standard_site().robots("User-agent: *\nDisallow: /feed.xml\n")
    registered = (RegisteredSource(f"{ROOT}/feed.xml", SourceRegistryKind.FEED, "acme.test", 0),)
    batch, _ = await collect(site, FirstPartyRequest(domain="acme.test", registered=registered))
    assert f"{ROOT}/feed.xml" not in site.hits
    assert batch.failure_code is SignalFailureCode.ROBOTS_DISALLOWED


async def test_registry_urls_with_credentials_are_refused_by_the_fetcher():
    site = standard_site()
    registered = (
        RegisteredSource(
            "https://user:pw@acme.test/feed.xml", SourceRegistryKind.FEED, "acme.test", 0
        ),
    )
    batch, _ = await collect(site, FirstPartyRequest(domain="acme.test", registered=registered))
    assert not any("user:pw" in hit for hit in site.hits)
    assert SignalFailureCode.UNSAFE_URL in {s.fetch_outcome for s in batch.sources}


@pytest.mark.parametrize("domain", ["", "not a domain", "acme..test", "localhost"])
async def test_an_invalid_domain_is_refused_before_any_request(domain):
    registered = (RegisteredSource(f"{ROOT}/feed.xml", SourceRegistryKind.FEED, "acme.test", 0),)
    batch, budget = await collect(Site(), FirstPartyRequest(domain=domain, registered=registered))
    assert (batch.outcome, budget.requests_made) == (ProviderOutcome.FAILED, 0)


async def test_a_nested_listing_is_not_read_as_an_article():
    """/blog -> /blog/press-releases and /blog/2026 are listings, not articles."""
    site = standard_site().html(
        f"{ROOT}/blog",
        page(
            body='<a href="/blog/press-releases">PR</a><a href="/blog/2026">2026</a>'
            '<a href="/blog/new-cto">CTO</a>'
        ),
    )
    await collect(site)
    assert f"{ROOT}/blog/press-releases" not in site.hits
    assert f"{ROOT}/blog/2026" not in site.hits
    assert f"{ROOT}/blog/new-cto" in site.hits


async def test_with_the_fallback_off_only_the_homepage_is_read():
    """DESIGN.md 15.3 gate 7: the reduced discovery ignores robots Disallow,
    so with it off a company with no registry and no stored discovery is
    read from its homepage (and the feeds that links) only."""
    site = standard_site()

    async def discover(domain):
        raise AssertionError("the discovery fallback must not run")

    policy = replace(DEFAULT_SIGNAL_POLICY, discovery_fallback_enabled=False)
    batch, budget = await collect(
        site, FirstPartyRequest(domain="acme.test"), policy=policy, discover=discover
    )

    assert batch.outcome is not ProviderOutcome.FAILED
    assert SourceFoundVia.OWN_DISCOVERY not in {s.found_via for s in batch.sources}
    assert budget.requests_made == len(site.hits)  # nothing reserved for a discovery


async def test_the_job_runs_with_the_fallback_off_by_default():
    from app.core.settings import Settings

    assert Settings.model_fields["signal_discovery_fallback_enabled"].default is False
