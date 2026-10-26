"""Language-consistency across company research: the discovery locale
filter (/de, /fr, /it duplicates dropped on English-default sites), the
fetcher's Accept-Language header, the extraction planner's English
preference with a fully-non-English fallback, and the prompt language
rule. No live network - discovery/fetcher paths go through
StreamingMockTransport (see tests/mock_transport.py)."""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
import pytest

from app.discovery import locale_filter
from app.domain.budget import DiscoveryBudget
from app.domain.extraction import DEFAULT_EXTRACTION_POLICY, ExtractorType
from app.domain.website_crawl import CleanDocument
from app.domain.website_discovery import DiscoveryPolicy, PageType
from app.extraction.planner import select_documents
from app.extraction.prompts import system_prompt_for
from app.net.fetcher import SafeFetcher
from app.services.website_discovery import WebsiteDiscoveryService
from tests.mock_transport import StreamingMockTransport, streaming_response

# --- Unit: pure locale_filter helpers ------------------------------------


def test_leading_locale_recognizes_language_codes_only():
    assert locale_filter.leading_locale("/de/about") == "de"
    assert locale_filter.leading_locale("/en-us/about") == "en-us"
    assert locale_filter.leading_locale("/about") is None
    # /us and /go are not ISO 639-1 language codes, so not locales.
    assert locale_filter.leading_locale("/us/pricing") is None
    assert locale_filter.leading_locale("/go/signup") is None


def test_is_english_locale_treats_missing_prefix_as_english():
    assert locale_filter.is_english_locale(None) is True
    assert locale_filter.is_english_locale("en") is True
    assert locale_filter.is_english_locale("en-gb") is True
    assert locale_filter.is_english_locale("de") is False


def test_site_defaults_to_english_from_html_lang():
    assert locale_filter.site_defaults_to_english(None) is True
    assert locale_filter.site_defaults_to_english("en") is True
    assert locale_filter.site_defaults_to_english("en-US") is True
    assert locale_filter.site_defaults_to_english("de") is False


# --- Discovery locale filter (integration) -------------------------------

_OLOSTEP_HTML = b"""
<html lang="en"><head><title>Olostep</title></head>
<body>
<a href="/about">About</a>
<a href="/products">Products</a>
<a href="/careers">Careers</a>
<a href="/leadership">Leadership</a>
<a href="/de/about">Uber uns</a>
<a href="/de/products">Produkte</a>
<a href="/de/careers">Karriere</a>
<a href="/fr/about">A propos</a>
<a href="/fr/products">Produits</a>
<a href="/it/about">Chi siamo</a>
</body></html>
"""


def _static_site(html: bytes, domain: str):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == domain and request.url.path in ("", "/"):
            return streaming_response(200, content=html, headers={"content-type": "text/html"})
        if request.url.path in ("/robots.txt", "/sitemap.xml"):
            return streaming_response(404)
        raise AssertionError(f"unexpected request: {request.url}")

    return handler


async def _discover(handler, domain: str):
    transport = StreamingMockTransport(handler)
    service = WebsiteDiscoveryService(policy=DiscoveryPolicy(), transport=transport)
    return await service.discover(domain)


async def test_non_english_locale_duplicates_are_dropped_on_english_site():
    result = await _discover(_static_site(_OLOSTEP_HTML, "olostep.com"), "olostep.com")

    locales = {locale_filter.leading_locale(urlsplit(p.normalized_url).path) for p in result.pages}
    assert locales == {None}  # every selected page is the default (English) variant
    # The six de/fr/it duplicates are gone; the distinct English pages remain.
    assert result.stats.non_english_pages_dropped == 6
    kept_types = {p.page_type for p in result.pages}
    assert {PageType.ABOUT, PageType.PRODUCTS, PageType.CAREERS, PageType.LEADERSHIP} <= kept_types


async def test_english_prefixed_pages_are_kept_and_other_locales_dropped():
    html = b"""
    <html lang="en"><head><title>EnSite</title></head>
    <body>
    <a href="/en/about">About</a>
    <a href="/en/careers">Careers</a>
    <a href="/de/about">Uber uns</a>
    </body></html>
    """
    result = await _discover(_static_site(html, "ensite.com"), "ensite.com")

    paths = {urlsplit(p.normalized_url).path for p in result.pages}
    assert "/en/about" in paths
    assert "/en/careers" in paths
    assert "/de/about" not in paths
    assert result.stats.non_english_pages_dropped == 1


async def test_fully_non_english_site_keeps_all_pages():
    html = b"""
    <html lang="de"><head><title>DeSite</title></head>
    <body>
    <a href="/de/ueber-uns">Uber uns</a>
    <a href="/de/karriere">Karriere</a>
    <a href="/ueber-uns">Uber uns</a>
    </body></html>
    """
    result = await _discover(_static_site(html, "desite.de"), "desite.de")

    assert result.stats.non_english_pages_dropped == 0
    paths = {urlsplit(p.normalized_url).path for p in result.pages}
    # Locale-prefixed German pages survive, because the site default is German.
    assert "/de/ueber-uns" in paths
    assert len(result.pages) >= 3


# --- Fetcher sends Accept-Language ---------------------------------------


async def test_safe_fetcher_sends_accept_language_english():
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return streaming_response(200, content=b"ok", headers={"content-type": "text/plain"})

    policy = DiscoveryPolicy()
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    budget = DiscoveryBudget(policy)
    await fetcher.fetch("https://example.com/", budget=budget)
    await fetcher.aclose()

    assert seen[0]["accept-language"] == "en-US,en;q=0.9"


# --- Extraction planner language preference ------------------------------


def _doc(url: str, *, page_type: PageType, language: str | None) -> CleanDocument:
    text = "x" * 1000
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
        raw_size_bytes=len(text),
        etag=None,
        last_modified=None,
        raw_content_hash="h",
        clean_content_hash=url,
        clean_text=text,
        clean_text_length=len(text),
        original_clean_text_length=len(text),
        truncated=False,
        title=None,
        description=None,
        language=language,
        parent_url=None,
    )


def test_planner_drops_non_english_documents():
    docs = [
        _doc("https://a.com/about", page_type=PageType.ABOUT, language="en"),
        _doc("https://a.com/de/about", page_type=PageType.ABOUT, language="de"),
        _doc("https://a.com/fr/about", page_type=PageType.ABOUT, language="fr-FR"),
    ]
    selected = select_documents(docs, policy=DEFAULT_EXTRACTION_POLICY)
    assert [d.normalized_url for d in selected] == ["https://a.com/about"]


def test_planner_keeps_language_unknown_documents():
    docs = [_doc("https://a.com/about", page_type=PageType.ABOUT, language=None)]
    selected = select_documents(docs, policy=DEFAULT_EXTRACTION_POLICY)
    assert [d.normalized_url for d in selected] == ["https://a.com/about"]


def test_planner_fully_non_english_site_still_yields_documents():
    docs = [
        _doc("https://a.de/ueber-uns", page_type=PageType.ABOUT, language="de"),
        _doc("https://a.de/produkte", page_type=PageType.PRODUCTS, language="de"),
    ]
    selected = select_documents(docs, policy=DEFAULT_EXTRACTION_POLICY)
    assert {d.normalized_url for d in selected} == {
        "https://a.de/ueber-uns",
        "https://a.de/produkte",
    }


# --- Prompt language rule ------------------------------------------------


@pytest.mark.parametrize("extractor", list(ExtractorType))
def test_every_prompt_requires_english_facts_and_verbatim_quotes(extractor: ExtractorType):
    prompt = system_prompt_for(extractor)
    assert "in English" in prompt
    assert "verbatim in its original language" in prompt
    assert "never translate a quote" in prompt
