from __future__ import annotations

import logging

from app.discovery.homepage_parser import RawLink, extract_links, extract_title


def test_extracts_relative_links():
    html = '<html><body><a href="/about">About</a></body></html>'
    links = extract_links(html, "https://example.com")
    assert links == [RawLink(url="https://example.com/about", anchor_text="About")]


def test_extracts_absolute_links():
    html = '<html><body><a href="https://example.com/careers">Careers</a></body></html>'
    links = extract_links(html, "https://example.com")
    assert links[0].url == "https://example.com/careers"


def test_strips_fragment_from_links():
    html = '<html><body><a href="/about#team">About</a></body></html>'
    links = extract_links(html, "https://example.com")
    assert links[0].url == "https://example.com/about"


def test_deduplicates_identical_links():
    html = """
    <html><body>
    <a href="/about">About</a>
    <a href="/about">About Us</a>
    </body></html>
    """
    links = extract_links(html, "https://example.com")
    assert len(links) == 1


def test_captures_anchor_text():
    html = '<html><body><a href="/careers">Join our team</a></body></html>'
    links = extract_links(html, "https://example.com")
    assert links[0].anchor_text == "Join our team"


def test_missing_anchor_text_is_none():
    html = '<html><body><a href="/careers"></a></body></html>'
    links = extract_links(html, "https://example.com")
    assert links[0].anchor_text is None


def test_ignores_mailto_links():
    html = '<html><body><a href="mailto:hi@example.com">Email</a></body></html>'
    assert extract_links(html, "https://example.com") == []


def test_ignores_tel_links():
    html = '<html><body><a href="tel:+1234567890">Call</a></body></html>'
    assert extract_links(html, "https://example.com") == []


def test_ignores_javascript_links():
    html = '<html><body><a href="javascript:void(0)">Click</a></body></html>'
    assert extract_links(html, "https://example.com") == []


def test_ignores_data_links():
    html = '<html><body><a href="data:text/plain,hello">Data</a></body></html>'
    assert extract_links(html, "https://example.com") == []


def test_ignores_bare_fragment_links():
    html = '<html><body><a href="#top">Top</a></body></html>'
    assert extract_links(html, "https://example.com") == []


def test_extracts_subdomain_links():
    html = '<html><body><a href="https://careers.example.com/">Careers</a></body></html>'
    links = extract_links(html, "https://example.com")
    assert links[0].url == "https://careers.example.com/"


def test_extracts_external_links():
    html = '<html><body><a href="https://boards.greenhouse.io/acme">Jobs</a></body></html>'
    links = extract_links(html, "https://example.com")
    assert links[0].url == "https://boards.greenhouse.io/acme"


def test_malformed_html_does_not_raise():
    html = "<html><body><a href=/broken<div>no closing tags"
    # BeautifulSoup's html.parser tolerates this - must not raise.
    links = extract_links(html, "https://example.com")
    assert isinstance(links, list)


def test_extract_title_returns_text():
    html = "<html><head><title>Acme Inc</title></head></html>"
    assert extract_title(html) == "Acme Inc"


def test_extract_title_missing_returns_none():
    html = "<html><head></head></html>"
    assert extract_title(html) is None


def test_extract_title_empty_returns_none():
    html = "<html><head><title></title></head></html>"
    assert extract_title(html) is None


def test_unresolvable_href_is_skipped_without_losing_the_other_links(caplog):
    html = (
        '<a href="/about">About</a>'
        '<a href="http://[::1">broken</a>'
        '<a href="https://[also-bad/x">broken too</a>'
        '<a href="/careers">Careers</a>'
    )
    with caplog.at_level(logging.WARNING, logger="app.discovery.homepage_parser"):
        links = extract_links(html, "https://acme.com/")

    assert [link.url for link in links] == ["https://acme.com/about", "https://acme.com/careers"]


def test_unresolvable_hrefs_log_one_bounded_line_with_a_count_and_no_href(caplog):
    html = "".join(f'<a href="http://[bad{i}">x</a>' for i in range(500))
    with caplog.at_level(logging.WARNING, logger="app.discovery.homepage_parser"):
        extract_links(html, "https://acme.com/" + "p" * 500)

    (record,) = caplog.records
    assert record.getMessage() == "homepage_parser.unresolvable_links_skipped"
    assert record.extra_fields["count"] == 500
    assert len(record.extra_fields["page_url"]) <= 200
    assert "bad" not in repr(record.extra_fields)  # attacker-controlled text is never logged


def test_a_page_with_only_valid_links_logs_nothing(caplog):
    with caplog.at_level(logging.WARNING, logger="app.discovery.homepage_parser"):
        extract_links('<a href="/ok">ok</a>', "https://acme.com/")
    assert caplog.records == []
