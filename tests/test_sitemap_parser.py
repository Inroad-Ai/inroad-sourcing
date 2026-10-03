from __future__ import annotations

import pytest

from app.discovery.sitemap_parser import SitemapParseError, parse_sitemap_xml
from app.domain.website_discovery import DiscoveryFailureReason

_URLSET_NS = b'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def test_parses_normal_urlset():
    xml = (
        b'<?xml version="1.0"?>'
        b"<urlset " + _URLSET_NS + b">"
        b"<url><loc>https://example.com/about</loc></url>"
        b"<url><loc>https://example.com/careers</loc></url>"
        b"</urlset>"
    )
    result = parse_sitemap_xml(xml)
    assert result.url_entries == ["https://example.com/about", "https://example.com/careers"]
    assert result.sitemap_index_urls == []


def test_parses_sitemap_index():
    xml = (
        b'<?xml version="1.0"?>'
        b"<sitemapindex " + _URLSET_NS + b">"
        b"<sitemap><loc>https://example.com/sitemap1.xml</loc></sitemap>"
        b"<sitemap><loc>https://example.com/sitemap2.xml</loc></sitemap>"
        b"</sitemapindex>"
    )
    result = parse_sitemap_xml(xml)
    assert result.sitemap_index_urls == [
        "https://example.com/sitemap1.xml",
        "https://example.com/sitemap2.xml",
    ]
    assert result.url_entries == []


def test_parses_urlset_without_namespace():
    xml = b"<urlset><url><loc>https://example.com/a</loc></url></urlset>"
    result = parse_sitemap_xml(xml)
    assert result.url_entries == ["https://example.com/a"]


def test_malformed_xml_raises_sitemap_parse_error():
    with pytest.raises(SitemapParseError) as exc_info:
        parse_sitemap_xml(b"<urlset><url><loc>not closed")
    assert exc_info.value.reason == DiscoveryFailureReason.MALFORMED_SITEMAP


def test_unexpected_root_element_raises():
    with pytest.raises(SitemapParseError):
        parse_sitemap_xml(b"<notasitemap></notasitemap>")


def test_empty_urlset_returns_no_entries():
    xml = b"<urlset></urlset>"
    result = parse_sitemap_xml(xml)
    assert result.url_entries == []
    assert result.sitemap_index_urls == []


def test_xxe_external_entity_is_rejected():
    malicious = (
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<urlset><url><loc>&xxe;</loc></url></urlset>"
    )
    with pytest.raises(SitemapParseError) as exc_info:
        parse_sitemap_xml(malicious)
    assert exc_info.value.reason == DiscoveryFailureReason.MALFORMED_SITEMAP


def test_billion_laughs_entity_expansion_is_rejected():
    malicious = (
        b'<?xml version="1.0"?>'
        b"<!DOCTYPE lolz ["
        b'<!ENTITY lol "lol">'
        b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
        b"]>"
        b"<urlset><url><loc>&lol2;</loc></url></urlset>"
    )
    with pytest.raises(SitemapParseError):
        parse_sitemap_xml(malicious)


def test_ignores_unrecognized_child_elements_in_urlset():
    xml = (
        b"<urlset><url><loc>https://example.com/a</loc><lastmod>2024-01-01</lastmod></url></urlset>"
    )
    result = parse_sitemap_xml(xml)
    assert result.url_entries == ["https://example.com/a"]
