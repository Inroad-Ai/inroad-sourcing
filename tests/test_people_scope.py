"""URL scope and FetchTarget (DESIGN.md 6.1 and 9): only the current
site's own host, over https, robots-allowed, is ever a fetch target - and
no profile URL, email or other extracted value can become one."""

from __future__ import annotations

import random

import pytest

from app.domain.people_acceptance import classify_profile_link
from app.people.scope import (
    CandidateSource,
    CurrentSite,
    FetchTarget,
    ScopeRejection,
    establish_current_site,
    plan_targets,
    probe_candidates,
    reusable_discovery_urls,
    revalidate,
)

SITE = CurrentSite(domain="acme.com", host="www.acme.com")
S = CandidateSource


def allow_all(path: str) -> bool:
    return True


def check(url: str, robots=allow_all, source=S.HOMEPAGE_LINK):
    return revalidate(url, site=SITE, source=source, robots_allows=robots)


# --- current site --------------------------------------------------------------


@pytest.mark.parametrize(
    ("landed", "host"),
    [("https://acme.com/", "acme.com"), ("https://www.acme.com/home", "www.acme.com")],
)
def test_current_site_is_the_domain_or_its_www_variant(landed, host):
    assert establish_current_site("Acme.com", landed) == CurrentSite("acme.com", host)


@pytest.mark.parametrize(
    "landed",
    [
        "http://acme.com/",  # http-only refused
        "https://acme-corp.com/",  # rebrand / redirect elsewhere
        "https://shop.acme.com/",  # subdomain is not the site
        "https://acme.com:8443/",
        "https://user@acme.com/",
        "https://acme.com.evil.io/",
    ],
)
def test_homepage_landing_elsewhere_has_no_current_site(landed):
    assert establish_current_site("acme.com", landed) is None


# --- revalidation ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.acme.com/team", "https://www.acme.com/team"),
        ("https://acme.com/team/", "https://www.acme.com/team"),  # www variant -> current host
        ("http://acme.com/about", "https://www.acme.com/about"),  # same-site http -> https
        ("https://WWW.ACME.COM/Leadership", "https://www.acme.com/Leadership"),
        ("https://www.acme.com:443/company/team.html", "https://www.acme.com/company/team.html"),
        ("https://www.acme.com/", "https://www.acme.com/"),
    ],
)
def test_on_site_urls_become_targets_on_the_current_host(url, expected):
    target = check(url)
    assert isinstance(target, FetchTarget)
    assert target.url == expected


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("", ScopeRejection.INVALID_URL),
        ("ftp://acme.com/team", ScopeRejection.NOT_HTTP),
        ("javascript:alert(1)", ScopeRejection.NOT_HTTP),
        ("mailto:jane@acme.com", ScopeRejection.NOT_HTTP),
        ("/team", ScopeRejection.NOT_HTTP),  # relative: the caller resolves first
        ("//acme.com/team", ScopeRejection.NOT_HTTP),
        ("https://user:pw@acme.com/team", ScopeRejection.USERINFO),
        ("https://acme.com@evil.com/team", ScopeRejection.USERINFO),
        ("https://acme.com:8443/team", ScopeRejection.PORT),
        ("http://acme.com:8080/team", ScopeRejection.PORT),
        ("https://evil.com/team", ScopeRejection.OFF_SITE),
        ("https://acme.com.evil.com/team", ScopeRejection.OFF_SITE),
        ("https://notacme.com/team", ScopeRejection.OFF_SITE),
        ("https://team.acme.com/", ScopeRejection.SUBDOMAIN),
        ("https://acme.com/team?page=2", ScopeRejection.QUERY),
        ("https://acme.com/team#leaders", ScopeRejection.FRAGMENT),
        ("https://acme.com/a/b/c/d/e", ScopeRejection.PATH_TOO_DEEP),
        ("https://acme.com/team.pdf", ScopeRejection.FILE_EXTENSION),
        ("https://acme.com/team/photo.jpg", ScopeRejection.FILE_EXTENSION),
        ("https://acme.com/blog/page/2", ScopeRejection.EXCLUDED_PATH),
        ("https://acme.com/author/jane", ScopeRejection.EXCLUDED_PATH),
        ("https://acme.com/login", ScopeRejection.EXCLUDED_PATH),
        ("https://acme.com/cdn-cgi/l/email-protection", ScopeRejection.EXCLUDED_PATH),
        ("https://acme.com/team/../admin", ScopeRejection.PATH_TRAVERSAL),
        ("https://acme.com/%2e%2e/admin", ScopeRejection.PATH_TRAVERSAL),
        ("https://acme.com/team%2fx", ScopeRejection.PATH_TRAVERSAL),
        ("https://acme.com\\@evil.com/", ScopeRejection.PATH_TRAVERSAL),
        ("https://acme.com/te am", ScopeRejection.INVALID_URL),
        ("https://acme.com/te\nam", ScopeRejection.INVALID_URL),
        ("https://acme.com/team\x00", ScopeRejection.INVALID_URL),
    ],
)
def test_rejections(url, reason):
    assert check(url) is reason


def test_robots_is_checked_on_the_normalized_path():
    seen: list[str] = []

    def robots(path: str) -> bool:
        seen.append(path)
        return path != "/team"

    assert check("https://acme.com/team/", robots=robots) is ScopeRejection.ROBOTS_DISALLOWED
    assert seen == ["/team"]


def test_fetch_target_cannot_be_constructed_outside_revalidate():
    with pytest.raises(TypeError):
        FetchTarget(url="https://www.acme.com/team", source=S.PROBE)
    with pytest.raises(TypeError):
        FetchTarget("https://linkedin.com/in/jane", S.PROBE, object())


# --- profile URLs are never fetch targets -------------------------------------------

PROFILE_URLS = [
    "https://www.linkedin.com/in/jane-doe",
    "https://linkedin.com/in/jane-doe/",
    "http://github.com/janedoe",
    "https://x.com/janedoe",
    "https://twitter.com/janedoe",
]


@pytest.mark.parametrize("url", PROFILE_URLS)
def test_profile_urls_are_rejected_as_fetch_targets(url):
    assert classify_profile_link(url).accepted  # a valid profile link...
    assert check(url) is ScopeRejection.OFF_SITE  # ...is never fetchable


def test_profile_urls_never_become_targets_from_any_source_or_robots():
    for source in CandidateSource:
        plan = plan_targets(
            [(url, source) for url in PROFILE_URLS],
            site=SITE,
            robots_allows=allow_all,
            max_targets=50,
        )
        assert plan.targets == ()


def test_randomized_extracted_values_never_become_targets():
    """Adversarial: profile URLs, emails and lookalike hosts in random
    shapes. Only URLs on the current host may ever pass."""
    rng = random.Random(9)
    hosts = [
        "linkedin.com", "www.linkedin.com", "github.com", "x.com", "evil.com",
        "acme.com.evil.com", "acmecom.net", "acme.co", "team.acme.com", "xn--acme-9qa.com",
    ]  # fmt: skip
    for _ in range(2000):
        host = rng.choice(hosts)
        scheme = rng.choice(["https://", "http://", "//", "", "HTTPS://"])
        path = rng.choice(["/in/jane", "/team", "/", "/janedoe", "/about/"])
        extra = rng.choice(["", "?x=1", "#y", "@acme.com", ":443", "\\@acme.com"])
        url = f"{scheme}{host}{extra}{path}"
        result = check(url)
        if isinstance(result, FetchTarget):
            assert result.url.startswith("https://www.acme.com/"), url
            assert host in ("acme.com",), url


def test_email_values_are_not_fetch_targets():
    for value in ("jane@acme.com", "mailto:jane@acme.com", "https://jane@acme.com/"):
        assert not isinstance(check(value), FetchTarget)


# --- planning ----------------------------------------------------------------------


def test_plan_orders_by_source_dedupes_and_caps():
    candidates = [
        ("https://acme.com/team", S.PROBE),
        ("https://acme.com/about", S.STORED_DISCOVERY),
        ("https://www.acme.com/team/", S.REGISTRY),
        ("https://acme.com/leadership", S.HOMEPAGE_LINK),
        ("https://evil.com/team", S.HOMEPAGE_LINK),
    ]
    plan = plan_targets(candidates, site=SITE, robots_allows=allow_all, max_targets=3)
    assert [(t.url, t.source) for t in plan.targets] == [
        ("https://www.acme.com/team", S.REGISTRY),
        ("https://www.acme.com/leadership", S.HOMEPAGE_LINK),
        ("https://www.acme.com/about", S.STORED_DISCOVERY),
    ]
    assert plan.rejections == {ScopeRejection.OFF_SITE: 1}


def test_duplicates_are_counted():
    candidates = [("https://acme.com/team", S.REGISTRY), ("https://acme.com/team/", S.PROBE)]
    plan = plan_targets(candidates, site=SITE, robots_allows=allow_all, max_targets=10)
    assert len(plan.targets) == 1
    assert plan.rejections == {ScopeRejection.DUPLICATE: 1}


def test_probes_are_the_three_fixed_paths_on_the_current_host():
    assert probe_candidates(SITE, max_probes=3) == [
        ("https://www.acme.com/team", S.PROBE),
        ("https://www.acme.com/about", S.PROBE),
        ("https://www.acme.com/leadership", S.PROBE),
    ]
    assert len(probe_candidates(SITE, max_probes=1)) == 1


def test_robots_disallowed_probe_is_not_planned():
    plan = plan_targets(
        probe_candidates(SITE, max_probes=3),
        site=SITE,
        robots_allows=lambda path: path != "/about",
        max_targets=10,
    )
    assert [t.url for t in plan.targets] == [
        "https://www.acme.com/team",
        "https://www.acme.com/leadership",
    ]


# --- stored discovery --------------------------------------------------------------


def test_stored_discovery_for_another_site_is_discarded_whole():
    urls = ["https://acme.com/team"]
    assert reusable_discovery_urls("https://acme-corp.com/", urls, site=SITE) is None
    assert reusable_discovery_urls("https://shop.acme.com/", urls, site=SITE) is None
    assert reusable_discovery_urls("not a url", urls, site=SITE) is None


def test_stored_discovery_urls_are_only_candidates():
    stored = ["https://acme.com/team", "https://evil.com/team", "https://acme.com/team?x=1"]
    urls = reusable_discovery_urls("https://acme.com/", stored, site=SITE)
    assert urls == tuple(stored)
    plan = plan_targets(
        [(url, S.STORED_DISCOVERY) for url in urls or ()],
        site=SITE,
        robots_allows=allow_all,
        max_targets=10,
    )
    assert [t.url for t in plan.targets] == ["https://www.acme.com/team"]


def test_site_targets_are_only_the_domain_or_its_www_variant():
    from app.people.scope import robots_target, site_root_target

    assert site_root_target("acme.com", "www.acme.com").url == "https://www.acme.com/"
    assert robots_target("acme.com", "acme.com").url == "https://acme.com/robots.txt"
    for host in ("evil.com", "acme.com.evil.com", "shop.acme.com", "linkedin.com"):
        assert site_root_target("acme.com", host) is None
        assert robots_target("acme.com", host) is None
    assert site_root_target("not a domain", "not a domain") is None
