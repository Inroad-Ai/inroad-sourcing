"""app/crawl/content_cleaner.py: deterministic HTML -> clean text +
metadata. No LLM. Covers noise removal, nested-block de-duplication (the
classic BeautifulSoup find_all(block_tags) bug), canonical URL handling,
metadata extraction, hashing semantics, and truncation metadata."""

from __future__ import annotations

from datetime import UTC, datetime

from app.crawl.content_cleaner import canonical_out_of_scope, clean
from app.domain.website_crawl import CrawlPolicy, FetchedDocument
from app.domain.website_discovery import PageType


def _doc(html: str, *, url: str = "https://acme.com/about") -> FetchedDocument:
    body = html.encode("utf-8")
    return FetchedDocument(
        url=url,
        final_url=url,
        normalized_url=url,
        status_code=200,
        content_type="text/html",
        raw_body=body,
        raw_size_bytes=len(body),
        etag=None,
        last_modified=None,
        fetched_at=datetime.now(UTC),
        depth=0,
        page_type=PageType.ABOUT,
        parent_url=None,
    )


def test_script_style_noscript_are_removed() -> None:
    html = (
        "<body><script>evil()</script><style>.x{}</style>"
        "<noscript>no js</noscript><p>Real text</p></body>"
    )
    result = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    assert "evil()" not in result.clean_text
    assert "no js" not in result.clean_text
    assert "Real text" in result.clean_text


def test_nested_block_text_is_not_duplicated() -> None:
    html = "<body><li>Item <p>with a nested paragraph</p></li></body>"
    result = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    assert result.clean_text.count("nested paragraph") == 1
    assert "Item with a nested paragraph" in result.clean_text or (
        "Item" in result.clean_text and "with a nested paragraph" in result.clean_text
    )


def test_nested_div_p_ul_each_emitted_exactly_once() -> None:
    html = "<body><div><p>A</p><ul><li>B</li></ul></div></body>"
    result = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    assert result.clean_text.count("A") == 1
    assert result.clean_text.count("B") == 1


def test_adjacent_blocks_do_not_run_together() -> None:
    html = "<body><h1>Careers</h1><p>We hire great people</p></body>"
    result = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    assert "CareersWe" not in result.clean_text
    assert "Careers" in result.clean_text
    assert "We hire great people" in result.clean_text


def test_canonical_url_in_scope_is_recorded() -> None:
    html = '<head><link rel="canonical" href="https://acme.com/about"></head><body></body>'
    result = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    assert result.canonical_url == "https://acme.com/about"
    assert not canonical_out_of_scope(result.canonical_url, root_hostname="acme.com")


def test_canonical_url_out_of_scope_is_still_recorded_not_corrected() -> None:
    html = '<head><link rel="canonical" href="https://evil.com/phish"></head><body></body>'
    result = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    assert result.canonical_url == "https://evil.com/phish"
    assert canonical_out_of_scope(result.canonical_url, root_hostname="acme.com")


def test_missing_canonical_is_none() -> None:
    html = "<head></head><body><p>No canonical here</p></body>"
    result = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    assert result.canonical_url is None


def test_metadata_extraction() -> None:
    html = """
    <html lang="en"><head>
    <title>Acme</title>
    <meta name="description" content="We build things">
    <meta property="og:title" content="Acme - About">
    </head><body><h1>About</h1></body></html>
    """
    result = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    assert result.title == "Acme"
    assert result.description == "We build things"
    assert result.language == "en"
    assert result.metadata["og_title"] == "Acme - About"
    assert any(h["text"] == "About" for h in result.metadata.get("headings", []))


def test_raw_content_hash_is_deterministic() -> None:
    html = "<body><p>Same content</p></body>"
    r1 = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    r2 = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")
    assert r1.raw_content_hash == r2.raw_content_hash


def test_clean_content_hash_identical_for_different_html_same_visible_text() -> None:
    html_a = "<body><p>Hello world</p></body>"
    html_b = '<body><!-- comment --><p class="x" data-y="z">Hello world</p></body>'
    r1 = clean(_doc(html_a), policy=CrawlPolicy(), root_hostname="acme.com")
    r2 = clean(_doc(html_b), policy=CrawlPolicy(), root_hostname="acme.com")
    assert r1.clean_content_hash == r2.clean_content_hash
    assert r1.raw_content_hash != r2.raw_content_hash


def test_clean_content_hash_differs_on_differing_text() -> None:
    r1 = clean(
        _doc("<body><p>Hello world</p></body>"), policy=CrawlPolicy(), root_hostname="acme.com"
    )
    r2 = clean(
        _doc("<body><p>Goodbye world</p></body>"), policy=CrawlPolicy(), root_hostname="acme.com"
    )
    assert r1.clean_content_hash != r2.clean_content_hash


def test_truncation_sets_metadata_correctly() -> None:
    long_text = "word " * 20_000  # much longer than default max_clean_text_chars
    html = f"<body><p>{long_text}</p></body>"
    policy = CrawlPolicy(max_clean_text_chars=100)
    result = clean(_doc(html), policy=policy, root_hostname="acme.com")

    assert result.truncated is True
    assert result.clean_text_length == 100
    assert result.original_clean_text_length > result.clean_text_length
    assert len(result.clean_text) == 100


def test_under_limit_text_is_not_truncated() -> None:
    html = "<body><p>Short text</p></body>"
    policy = CrawlPolicy(max_clean_text_chars=10_000)
    result = clean(_doc(html), policy=policy, root_hostname="acme.com")

    assert result.truncated is False
    assert result.clean_text_length == result.original_clean_text_length


def test_non_utf8_bytes_decoded_without_raising() -> None:
    doc = FetchedDocument(
        url="https://acme.com/about",
        final_url="https://acme.com/about",
        normalized_url="https://acme.com/about",
        status_code=200,
        content_type="text/html",
        raw_body=b"<body><p>Valid \xff\xfe invalid bytes</p></body>",
        raw_size_bytes=10,
        etag=None,
        last_modified=None,
        fetched_at=datetime.now(UTC),
        depth=0,
        page_type=PageType.ABOUT,
        parent_url=None,
    )
    result = clean(doc, policy=CrawlPolicy(), root_hostname="acme.com")
    assert "Valid" in result.clean_text


def test_the_largest_apple_touch_icon_is_the_logo() -> None:
    html = (
        '<html><head><link rel="icon" sizes="32x32" href="/f32.png">'
        '<link rel="apple-touch-icon" sizes="120x120" href="/a120.png">'
        '<link rel="apple-touch-icon" sizes="180x180" href="/a180.png">'
        "</head><body><p>x</p></body></html>"
    )

    result = clean(_doc(html), policy=CrawlPolicy(), root_hostname="acme.com")

    assert result.metadata["icon"] == "https://acme.com/a180.png"


def test_a_favicon_stands_in_and_an_insecure_icon_is_dropped() -> None:
    favicon = '<html><head><link rel="shortcut icon" href="//cdn.acme.com/f.ico"></head></html>'
    insecure = '<html><head><link rel="icon" href="http://acme.com/f.ico"></head></html>'

    assert (
        clean(_doc(favicon), policy=CrawlPolicy(), root_hostname="acme.com").metadata["icon"]
        == "https://cdn.acme.com/f.ico"
    )
    assert (
        "icon" not in clean(_doc(insecure), policy=CrawlPolicy(), root_hostname="acme.com").metadata
    )
