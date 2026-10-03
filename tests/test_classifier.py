from __future__ import annotations

import pytest

from app.discovery.classifier import classify
from app.domain.website_discovery import PageType


def test_home_for_root_path():
    assert classify("https://example.com/") == PageType.HOME
    assert classify("https://example.com") == PageType.HOME


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/careers", PageType.CAREERS),
        ("/careers/apply/engineer/123", PageType.CAREERS),
        ("/jobs", PageType.JOBS),
        ("/open-roles", PageType.JOBS),
        ("/about", PageType.ABOUT),
        ("/company", PageType.COMPANY),
        ("/team", PageType.TEAM),
        ("/leadership", PageType.LEADERSHIP),
        ("/founders", PageType.LEADERSHIP),
        ("/people", PageType.PEOPLE),
        ("/engineering", PageType.ENGINEERING),
        ("/products", PageType.PRODUCTS),
        ("/product", PageType.PRODUCT),
        ("/blog", PageType.BLOG),
        ("/blog/some-post", PageType.BLOG),
        ("/news", PageType.NEWS),
        ("/press", PageType.PRESS),
        ("/newsroom", PageType.PRESS),
        ("/contact", PageType.CONTACT),
        ("/customers", PageType.CUSTOMERS),
        ("/case-studies/acme", PageType.CUSTOMERS),
        ("/security", PageType.SECURITY),
        ("/docs", PageType.DOCS),
        ("/docs/api-reference", PageType.DOCS),
    ],
)
def test_path_based_classification(path, expected):
    assert classify(f"https://example.com{path}") == expected


def test_unknown_path_is_other():
    assert classify("https://example.com/some-random-page") == PageType.OTHER


def test_legal_boilerplate_does_not_match_unrelated_keywords():
    """Regression: 'peoples-trust' must not classify as PEOPLE, and
    'app-developer-agreement' must not classify as ENGINEERING - both are
    legal pages, not team/eng pages."""
    assert classify("https://stripe.com/legal/peoples-trust") == PageType.OTHER
    assert classify("https://stripe.com/legal/app-developer-agreement") == PageType.OTHER


def test_privacy_and_terms_are_low_value_other():
    assert classify("https://example.com/privacy") == PageType.OTHER
    assert classify("https://example.com/terms") == PageType.OTHER


def test_anchor_text_assists_ambiguous_path():
    assert classify("https://example.com/x1a2", anchor_text="Careers at Acme") == PageType.CAREERS


def test_anchor_text_does_not_override_strong_path_signal():
    assert classify("https://example.com/about", anchor_text="Careers at Acme") == PageType.ABOUT


def test_no_anchor_text_falls_back_to_other():
    assert classify("https://example.com/x1a2", anchor_text=None) == PageType.OTHER


def test_leadership_takes_priority_over_about_for_compound_path():
    assert classify("https://example.com/about/leadership") == PageType.LEADERSHIP
