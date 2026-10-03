from __future__ import annotations

from app.discovery.robots_parser import extract_sitemap_urls


def test_missing_sitemap_directive_returns_empty():
    robots = "User-agent: *\nDisallow: /admin\n"
    assert extract_sitemap_urls(robots, base_url="https://example.com") == []


def test_single_absolute_sitemap():
    robots = "Sitemap: https://example.com/sitemap.xml\n"
    assert extract_sitemap_urls(robots, base_url="https://example.com") == [
        "https://example.com/sitemap.xml"
    ]


def test_multiple_sitemap_declarations():
    robots = (
        "Sitemap: https://example.com/sitemap1.xml\nSitemap: https://example.com/sitemap2.xml\n"
    )
    result = extract_sitemap_urls(robots, base_url="https://example.com")
    assert result == [
        "https://example.com/sitemap1.xml",
        "https://example.com/sitemap2.xml",
    ]


def test_relative_sitemap_resolved_against_base_url():
    robots = "Sitemap: /sitemap.xml\n"
    assert extract_sitemap_urls(robots, base_url="https://example.com") == [
        "https://example.com/sitemap.xml"
    ]


def test_duplicate_sitemap_entries_deduplicated():
    robots = "Sitemap: https://example.com/sitemap.xml\nSitemap: https://example.com/sitemap.xml\n"
    assert extract_sitemap_urls(robots, base_url="https://example.com") == [
        "https://example.com/sitemap.xml"
    ]


def test_case_insensitive_directive_name():
    robots = "SITEMAP: https://example.com/sitemap.xml\n"
    assert extract_sitemap_urls(robots, base_url="https://example.com") == [
        "https://example.com/sitemap.xml"
    ]


def test_malformed_lines_are_skipped_not_fatal():
    robots = "this is not a valid robots line\nSitemap: https://example.com/sitemap.xml\n#comment\n"
    assert extract_sitemap_urls(robots, base_url="https://example.com") == [
        "https://example.com/sitemap.xml"
    ]


def test_empty_robots_text_returns_empty():
    assert extract_sitemap_urls("", base_url="https://example.com") == []


def test_blank_sitemap_value_ignored():
    robots = "Sitemap:   \nSitemap: https://example.com/sitemap.xml\n"
    assert extract_sitemap_urls(robots, base_url="https://example.com") == [
        "https://example.com/sitemap.xml"
    ]
