"""Package-registry open sources (app/discovery/open_sources/dev_platforms.py).
Pure: every body is a small inline sample shaped like the live response
(packages.ecosyste.ms and registry.npmjs.org, checked Dec 2026)."""

from __future__ import annotations

import json
from datetime import date
from urllib.parse import parse_qs, urlsplit

import pytest

from app.discovery.open_sources import dev_platforms
from app.domain.open_sources import OpenSourceParseError

TODAY = date(2026, 12, 10)


def _json(payload) -> bytes:
    return json.dumps(payload).encode()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://mistral.ai", "mistral.ai"),
        ("https://docs.corsair.dev/sdk", "corsair.dev"),
        ("www.acme.co.uk", "acme.co.uk"),
        ("https://github.com/acme/sdk", None),
        ("https://acme.github.io/sdk", None),
        ("https://acme-demo.vercel.app", None),
        ("https://acme.readthedocs.io/en/latest", None),
        ("https://xsai.js.org", None),
        ("https://gitlab.com/acme/sdk", None),
        ("https://acme.gitbook.io", None),
        ("https://sites.google.com/view/acme", None),
        ("https://fontpkg.org", None),
        ("https://cs.stanford.edu/acme", None),
        ("https://www.ox.ac.uk", None),
        ("", None),
        (None, None),
    ],
)
def test_company_domain_keeps_only_company_sites(url, expected):
    assert dev_platforms.company_domain(url) == expected


# ------------------------------------------------------------------ PyPI


def _pypi(name, homepage, *, first="2026-12-09T10:00:00.000000Z", **extra):
    return {
        "name": name,
        "homepage": homepage,
        "first_release_published_at": first,
        "keywords_array": ["ai", "sdk"],
        "metadata": {
            "classifiers": [
                "Programming Language :: Python :: 3",
                "Topic :: Scientific/Engineering :: Artificial Intelligence",
            ]
        },
        "maintainers": [{"login": "jane", "email": "jane@example.com", "name": "Jane"}],
        **extra,
    }


def test_pypi_keeps_new_packages_with_a_company_home_page_one_lead_per_domain():
    body = _json(
        [
            _pypi("mistralai-workflows", "https://mistral.ai"),
            _pypi("mistralai-plugins", "https://docs.mistral.ai/plugins"),
            _pypi("tefq", None, documentation_url="https://tefq.readthedocs.io/"),
            _pypi("hobby", "https://github.com/jane/hobby"),
            _pypi("old-thing", "https://oldco.com", first="2019-01-01T00:00:00.000000Z"),
            _pypi("fonts", "https://fontpkg.org"),
            _pypi("enrolamiento", None, documentation_url="https://developers.enrolamiento.cl"),
        ]
    )
    parsed = dev_platforms.pypi_parse(body, TODAY)
    assert parsed.raw_rows == 7
    assert [(e.external_id, e.company_name) for e in parsed.entries] == [
        ("mistral.ai", "mistral"),
        ("enrolamiento.cl", "enrolamiento"),
    ]
    mistral = parsed.entries[0]
    assert mistral.source == "pypi_packages"
    assert mistral.domain == "mistral.ai" and mistral.country == ""
    assert mistral.industry_hint == "Artificial Intelligence"
    assert mistral.raw_data["packages"] == ["mistralai-workflows", "mistralai-plugins"]
    assert mistral.raw_data["first_release"] == "2026-12-09"


def test_pypi_never_keeps_maintainer_data():
    parsed = dev_platforms.pypi_parse(_json([_pypi("acme-sdk", "https://acme.io")]), TODAY)
    stored = json.dumps(parsed.entries[0].raw_data)
    assert "jane" not in stored.lower() and "@" not in stored


def test_pypi_pages_ask_for_the_last_two_days_newest_first():
    pages = dev_platforms.pypi_pages(TODAY)
    assert len(pages) == dev_platforms.PYPI_MAX_PAGES
    assert {p.query for p in pages} == {"pypi"}
    assert all(p.page_size == dev_platforms.PYPI_PAGE_SIZE for p in pages)
    first = urlsplit(pages[0].url)
    assert first.hostname == dev_platforms.PYPI_PACKAGES.host
    params = parse_qs(first.query)
    assert params["created_after"] == ["2026-12-08T00:00:00Z"]
    assert params["created_before"] == ["2026-12-10T00:00:00Z"]
    assert params["sort"] == ["created_at"] and params["order"] == ["desc"]
    assert [parse_qs(urlsplit(p.url).query)["page"] for p in pages[:2]] == [["1"], ["2"]]


@pytest.mark.parametrize("body", [b"<html>", b'{"error": "rate limited"}'])
def test_pypi_rejects_an_unexpected_body(body):
    with pytest.raises(OpenSourceParseError):
        dev_platforms.pypi_parse(body, TODAY)


# ------------------------------------------------------------------ npm


def _npm(name, homepage, *, published="2026-12-01T10:00:00.000Z"):
    return {
        "downloads": {"weekly": 10},
        "package": {
            "name": name,
            "keywords": ["sdk"],
            "date": published,
            "publisher": {"email": "dev@example.com", "username": "dev"},
            "maintainers": [{"email": "dev@example.com", "username": "dev"}],
            "links": {"homepage": homepage, "npm": f"https://www.npmjs.com/package/{name}"},
        },
    }


def test_npm_keeps_recent_packages_with_a_company_home_page():
    body = _json(
        {
            "objects": [
                _npm("@daytona/sdk", "https://www.daytona.io/docs"),
                _npm("@daytonaio/sdk", "https://daytona.io"),
                _npm("left-pad", "https://github.com/x/left-pad#readme"),
                _npm("stale", "https://stale.dev", published="2024-01-01T00:00:00.000Z"),
                _npm("demo", "https://demo-thing.netlify.app"),
                _npm("plain-sdk", "https://plainco.com"),
            ],
            "total": 6,
        }
    )
    parsed = dev_platforms.npm_parse(body, TODAY)
    assert parsed.raw_rows == 6
    assert [e.external_id for e in parsed.entries] == ["daytona.io", "plainco.com"]
    daytona = parsed.entries[0]
    assert daytona.source == "npm_packages" and daytona.company_name == "daytona"
    assert daytona.raw_data["packages"] == ["@daytona/sdk", "@daytonaio/sdk"]
    assert daytona.raw_data["scope"] == "daytona"
    assert parsed.entries[1].raw_data["scope"] is None
    assert "@example.com" not in json.dumps([e.raw_data for e in parsed.entries])


def test_npm_pages_read_each_keyword_in_order():
    pages = dev_platforms.npm_pages(TODAY)
    assert len(pages) == len(dev_platforms.NPM_KEYWORDS) * dev_platforms.NPM_PAGES_PER_KEYWORD
    assert len(pages) <= 60  # API_POLICY.max_total_requests
    sdk = [p for p in pages if p.query == "sdk"]
    assert [parse_qs(urlsplit(p.url).query)["from"] for p in sdk[:2]] == [["0"], ["250"]]
    assert parse_qs(urlsplit(sdk[0].url).query)["text"] == ["keywords:sdk"]
    assert all(urlsplit(p.url).hostname == dev_platforms.NPM_PACKAGES.host for p in pages)


def test_npm_rejects_an_unexpected_body():
    with pytest.raises(OpenSourceParseError):
        dev_platforms.npm_parse(_json({"error": "nope"}), TODAY)


def test_npm_empty_page_is_not_an_error():
    parsed = dev_platforms.npm_parse(_json({"objects": [], "total": 0}), TODAY)
    assert parsed.entries == [] and parsed.raw_rows == 0
