from __future__ import annotations

from app.discovery.scope_policy import classify_scope, registrable_domain
from app.domain.website_discovery import SiteScope


def test_exact_host_is_root_site():
    assert (
        classify_scope("https://stripe.com/about", root_hostname="stripe.com")
        == SiteScope.ROOT_SITE
    )


def test_www_variant_is_root_site():
    assert (
        classify_scope("https://www.stripe.com/about", root_hostname="stripe.com")
        == SiteScope.ROOT_SITE
    )


def test_root_without_www_matches_www_root_hostname():
    assert (
        classify_scope("https://stripe.com/about", root_hostname="www.stripe.com")
        == SiteScope.ROOT_SITE
    )


def test_same_registrable_domain_subdomain_is_not_root_site():
    assert (
        classify_scope("https://careers.stripe.com/", root_hostname="stripe.com")
        == SiteScope.SAME_ORGANIZATION_SUBDOMAIN
    )


def test_docs_subdomain_is_same_organization():
    assert (
        classify_scope("https://docs.stripe.com/api", root_hostname="stripe.com")
        == SiteScope.SAME_ORGANIZATION_SUBDOMAIN
    )


def test_external_domain_is_external():
    assert (
        classify_scope("https://boards.greenhouse.io/stripe", root_hostname="stripe.com")
        == SiteScope.EXTERNAL
    )


def test_lookalike_domain_is_external_not_naive_suffix_match():
    """notstripe.com would pass a naive hostname.endswith('stripe.com')
    check - it must not."""
    assert (
        classify_scope("https://notstripe.com/about", root_hostname="stripe.com")
        == SiteScope.EXTERNAL
    )


def test_multi_part_tld_registrable_domain():
    assert registrable_domain("careers.stripe.co.uk") == "stripe.co.uk"
    assert registrable_domain("stripe.co.uk") == "stripe.co.uk"


def test_different_multi_part_tld_company_is_external():
    assert (
        classify_scope("https://careers.otherco.co.uk/", root_hostname="stripe.co.uk")
        == SiteScope.EXTERNAL
    )


def test_registrable_domain_offline_no_network(monkeypatch):
    """tldextract must never make a network call - this is enforced by
    construction (suffix_list_urls=()), but assert the behavior holds for
    an uncommon-but-real multi-part suffix too."""
    assert registrable_domain("sub.example.com.au") == "example.com.au"
