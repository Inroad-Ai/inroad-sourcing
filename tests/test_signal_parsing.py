"""Feed, article and date parsing (app/signals/feeds.py, article.py,
dates.py). Hostile and malformed inputs are refused, never repaired."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

import app.signals
from app.domain.signals import PublishedAtSource
from app.signals.article import MAX_BODY_CHARS, parse_article
from app.signals.dates import parse_datetime, plausible
from app.signals.feeds import (
    MAX_SUMMARY_CHARS,
    FeedParseError,
    discover_feed_links,
    looks_like_feed,
    parse_feed,
)
from app.signals.robots_directives import SKIP_DIRECTIVES

BASE = "https://acme.test/blog"

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Acme Blog</title>
<item><title>We raised our Series B</title><link>https://acme.test/blog/series-b</link>
<pubDate>Tue, 13 Oct 2026 09:00:00 GMT</pubDate>
<description>&lt;p&gt;Today we announced our &lt;b&gt;$40M&lt;/b&gt;
Series B.&lt;/p&gt;</description></item>
<item><title>Relative link</title><link>/blog/relative</link></item>
<item><title>Guid only</title><guid>https://acme.test/blog/guid</guid></item>
<item><title>Guid not a link</title><guid isPermaLink="false">tag:acme,2026:1</guid></item>
<item><title></title><link>https://acme.test/blog/untitled</link></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Acme</title>
<entry><title>Launch</title><link rel="alternate" href="https://acme.test/news/launch"/>
<link rel="edit" href="https://acme.test/edit/1"/>
<published>2026-10-01T08:00:00+02:00</published><updated>2026-10-19T08:00:00Z</updated>
<summary type="html">We launched Acme Flow.</summary></entry>
<entry><title>Only updated</title><link href="https://acme.test/news/updated"/>
<updated>2026-10-19T08:00:00Z</updated></entry>
</feed>"""

RDF = b"""<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
<item><title>RDF item</title><link>https://acme.test/rdf/1</link><dc:date>2026-09-30</dc:date></item>
</rdf:RDF>"""


# --- feeds --------------------------------------------------------------------------------


def test_rss_entries_resolve_links_strip_html_and_keep_publication_dates():
    feed = parse_feed(RSS, base_url=BASE, max_entries=50)
    links = [entry.link for entry in feed.entries]
    assert links == [
        "https://acme.test/blog/series-b",
        "https://acme.test/blog/relative",
        "https://acme.test/blog/guid",
    ]
    first = feed.entries[0]
    assert first.summary == "Today we announced our $40M Series B."
    assert first.published_at == datetime(2026, 10, 13, 9, 0, tzinfo=UTC)
    # no link and a non-permalink guid; untitled entries are dropped too
    assert feed.entries_without_link == 2


def test_atom_uses_published_never_updated():
    feed = parse_feed(ATOM, base_url=BASE, max_entries=50)
    launch, only_updated = feed.entries
    assert launch.link == "https://acme.test/news/launch"
    assert launch.published_at == datetime(2026, 10, 1, 6, 0, tzinfo=UTC)
    assert only_updated.published_at is None


def test_rdf_feeds_and_dc_dates():
    (entry,) = parse_feed(RDF, base_url=BASE, max_entries=50).entries
    assert entry.published_at == datetime(2026, 9, 30, tzinfo=UTC)


def test_entry_count_is_capped():
    assert len(parse_feed(RSS, base_url=BASE, max_entries=1).entries) == 1


def test_long_summaries_are_cut_and_marked():
    body = (
        b"<rss><channel><item><title>T</title><link>https://acme.test/a</link><description>"
        + b"x" * (MAX_SUMMARY_CHARS + 10)
        + b"</description></item></channel></rss>"
    )
    (entry,) = parse_feed(body, base_url=BASE, max_entries=5).entries
    assert len(entry.summary) == MAX_SUMMARY_CHARS and entry.summary_truncated


@pytest.mark.parametrize(
    "body",
    [
        b"not xml at all",
        b"<html><body>a page</body></html>",
        b"<rss><nochannel/></rss>",
        b"<feed><entry/></feed>",  # not the Atom namespace
        # billion laughs: defusedxml refuses entity declarations
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]>'
        b"<rss><channel><item><title>&lol2;</title></item></channel></rss>",
        # external entity
        b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<rss><channel><item><title>&xxe;</title></item></channel></rss>",
    ],
)
def test_malformed_and_hostile_feeds_are_refused(body):
    with pytest.raises(FeedParseError):
        parse_feed(body, base_url=BASE, max_entries=5)


def test_feed_sniffing():
    assert looks_like_feed(RSS) and looks_like_feed(ATOM) and looks_like_feed(b"  <rss>")
    assert not looks_like_feed(b"<!doctype html><html>")


def test_feed_autodiscovery():
    html = """<html><head>
    <link rel="alternate" type="application/rss+xml" href="/feed.xml">
    <link rel="alternate" type="application/atom+xml" href="https://acme.test/atom">
    <link rel="alternate" type="text/html" hreflang="de" href="/de">
    <link rel="stylesheet" href="/s.css">
    <link rel="alternate" type="application/rss+xml" href="/feed.xml">
    </head></html>"""
    assert discover_feed_links(html, base_url="https://acme.test/blog/") == [
        "https://acme.test/feed.xml",
        "https://acme.test/atom",
    ]


# --- articles --------------------------------------------------------------------------------


def _page(head: str = "", body: str = "") -> str:
    return f"<html><head>{head}</head><body>{body}</body></html>"


def test_json_ld_date_published_wins_and_date_modified_is_ignored():
    head = """<script type="application/ld+json">{"@context": "https://schema.org",
      "@graph": [{"@type": "Organization", "name": "Acme Inc."},
                 {"@type": ["NewsArticle"], "dateModified": "2026-10-19",
                  "datePublished": "2026-10-13T09:00:00Z",
                  "publisher": {"@type": "Organization", "name": "Acme"}}]}</script>
      <meta property="article:published_time" content="2020-01-01">"""
    page = parse_article(_page(head), url="https://acme.test/news/a")
    assert page.published is not None
    assert page.published.source is PublishedAtSource.JSON_LD_DATE_PUBLISHED
    assert page.published.value == datetime(2026, 10, 13, 9, tzinfo=UTC)
    assert page.site_names == ("Acme Inc.", "Acme")


def test_only_date_modified_means_no_publication_date():
    head = (
        '<script type="application/ld+json">'
        '{"@type": "Article", "dateModified": "2026-10-19"}</script>'
    )
    assert parse_article(_page(head), url="https://acme.test/a").published is None


@pytest.mark.parametrize(
    ("head", "body", "source"),
    [
        (
            '<meta property="article:published_time" content="2026-10-13T09:00:00+00:00">',
            "",
            PublishedAtSource.META_ARTICLE_PUBLISHED_TIME,
        ),
        (
            "",
            '<time itemprop="datePublished" datetime="2026-10-13">Oct 13</time>',
            PublishedAtSource.TIME_ELEMENT,
        ),
        (
            "",
            '<article><time datetime="2026-10-13">Oct 13</time><p>x</p></article>',
            PublishedAtSource.TIME_ELEMENT,
        ),
    ],
)
def test_fallback_publication_dates(head, body, source):
    page = parse_article(_page(head, body), url="https://acme.test/a")
    assert page.published is not None and page.published.source is source


def test_a_bare_time_outside_any_article_is_not_a_publication_date():
    page = parse_article(
        _page(body='<p><time datetime="2026-10-13">x</time></p>'), url="https://acme.test/a"
    )
    assert page.published is None


def test_malformed_json_ld_contributes_nothing():
    head = '<script type="application/ld+json">{"@type": "Article", "datePublished": </script>'
    assert parse_article(_page(head), url="https://acme.test/a").published is None


@pytest.mark.parametrize(
    ("meta", "skip"),
    [
        ('<meta name="robots" content="noindex, follow">', True),
        ('<meta name="robots" content="NOARCHIVE">', True),
        ('<meta name="IntroLeeSourcingBot" content="nosnippet">', True),
        ('<meta name="robots" content="none">', True),
        ('<meta name="googlebot" content="noindex">', False),  # not addressed to us
        ('<meta name="robots" content="index, follow">', False),
    ],
)
def test_robots_meta_directives(meta, skip):
    directives = parse_article(_page(meta), url="https://acme.test/a").directives
    assert bool(directives & SKIP_DIRECTIVES) is skip


def test_body_text_excludes_boilerplate_and_is_bounded():
    body = (
        "<nav>Menu Pricing</nav><article><h1>Title</h1><p>We raised money.</p>"
        "<script>var secret = 1;</script><footer>Copyright</footer></article>"
    )
    page = parse_article(_page(body=body), url="https://acme.test/a")
    assert "We raised money." in page.body_text
    assert "Menu" not in page.body_text and "secret" not in page.body_text
    assert "Copyright" not in page.body_text
    long = parse_article(
        _page(body="<main><p>" + "y" * (MAX_BODY_CHARS + 5) + "</p></main>"),
        url="https://acme.test/a",
    )
    assert len(long.body_text) == MAX_BODY_CHARS and long.body_truncated


def test_title_canonical_and_links():
    head = '<title> Acme raises $40M </title><link rel="canonical" href="/news/series-b">'
    page = parse_article(
        _page(head, '<a href="/news/x">x</a>'),
        url="https://www.acme.test/news/series-b?utm_source=x",
    )
    assert page.title == "Acme raises $40M"
    assert page.canonical_url == "https://www.acme.test/news/series-b"
    assert page.links == ["https://www.acme.test/news/x"]


# --- dates ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-10-13", datetime(2026, 10, 13, tzinfo=UTC)),
        ("2026-10-13T09:00:00Z", datetime(2026, 10, 13, 9, tzinfo=UTC)),
        ("2026-10-13T09:00:00", datetime(2026, 10, 13, 9, tzinfo=UTC)),  # no zone: read as UTC
        (
            "2026-10-13T11:00:00+02:00",
            datetime(2026, 10, 13, 11, tzinfo=timezone(timedelta(hours=2))),
        ),
        ("Tue, 13 Oct 2026 09:00:00 GMT", datetime(2026, 10, 13, 9, tzinfo=UTC)),
        ("next tuesday", None),
        ("", None),
        (None, None),
        ("2026-13-45", None),
        ("x" * 100, None),
    ],
)
def test_parse_datetime(raw, expected):
    assert parse_datetime(raw) == expected


def test_implausible_dates_are_dropped():
    now = datetime(2026, 10, 20, tzinfo=UTC)
    assert plausible(datetime(1970, 1, 1, tzinfo=UTC), observed_at=now) is None
    assert plausible(now + timedelta(days=3), observed_at=now) is None
    assert plausible(now - timedelta(days=3), observed_at=now) == now - timedelta(days=3)


# --- boundary -------------------------------------------------------------------------


def test_the_signals_package_imports_no_network_or_database_library():
    forbidden = {
        "httpx",
        "httpcore",
        "socket",
        "requests",
        "aiohttp",
        "urllib3",
        "sqlalchemy",
        "asyncpg",
        "redis",
    }
    for path in Path(app.signals.__file__).parent.glob("*.py"):
        imported: set[str] = set()
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        assert imported & forbidden == set(), path.name


def test_testimonial_blocks_are_not_body_text():
    from app.signals.article import parse_article

    page = parse_article(
        "<html><body><article><p>Acme ships widgets.</p>"
        "<blockquote>With Acme, we raised our Series B faster.</blockquote>"
        "<figure><figcaption>We launched Globex Pay.</figcaption></figure>"
        "</article></body></html>",
        url="https://acme.com/news/x",
    )
    assert "widgets" in page.body_text
    assert "Series B" not in page.body_text and "Globex Pay" not in page.body_text


@pytest.mark.parametrize(
    "body",
    [
        b"\xef\xbb\xbf<?xml version='1.0'?><rss/>",
        b"<!-- generated by a CMS -->\n<rss version='2.0'/>",
        b"<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'/>",
    ],
)
def test_feeds_are_recognized_behind_a_bom_a_comment_or_an_rdf_root(body):
    from app.signals.feeds import looks_like_feed

    assert looks_like_feed(body)


def test_html_is_not_a_feed():
    from app.signals.feeds import looks_like_feed

    assert not looks_like_feed(b"<!doctype html><html></html>")
    assert not looks_like_feed(b"<!-- unterminated")


def test_a_huge_feed_builds_only_the_entries_it_keeps():
    from app.signals import feeds

    items = "".join(
        f"<item><title>t{i}</title><link>https://acme.com/{i}</link></item>" for i in range(5000)
    )
    built = 0
    real = feeds._rss_item

    def counting(node, base_url):
        nonlocal built
        built += 1
        return real(node, base_url)

    import unittest.mock

    with unittest.mock.patch.object(feeds, "_rss_item", counting):
        parsed = feeds.parse_feed(
            f"<rss><channel>{items}</channel></rss>".encode(),
            base_url="https://acme.com/",
            max_entries=10,
        )
    assert len(parsed.entries) == 10 and built == 10
