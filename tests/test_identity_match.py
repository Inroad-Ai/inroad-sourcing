"""Pure matching rules (app/signals/identity_match.py): which links are
company-site candidates and which names match. No network."""

from __future__ import annotations

import pytest

from app.domain.signal_identity import MentionLink
from app.signals.identity_match import (
    matching_site_name,
    matching_title,
    name_keys,
    site_candidates,
)


def link(url: str, *, board: tuple[str, str] | None = None) -> MentionLink:
    host = url.split("/")[2]
    if board is None:
        return MentionLink(url, host)
    return MentionLink(url, host, board_provider=board[0], board_token=board[1])


# --- candidates -----------------------------------------------------------------------


def test_candidates_are_registrable_domains_in_item_order():
    links = [
        link("https://careers.acme.co.uk/jobs"),
        link("https://www.acme.co.uk/"),
        link("https://globex.com/about"),
    ]
    candidates = site_candidates(links, limit=5)
    assert [c.domain for c in candidates] == ["acme.co.uk", "globex.com"]
    assert candidates[0].link.url == "https://careers.acme.co.uk/jobs"
    assert candidates[0].label == "acme"


def test_boards_platforms_and_non_public_hosts_are_never_candidates():
    links = [
        link("https://jobs.lever.co/acme", board=("lever", "acme")),
        link("https://www.linkedin.com/company/acme"),
        link("https://github.com/acme"),
        link("https://acme.notion.site/jobs"),
        link("https://grnh.se/abc123"),
        link("https://localhost/"),
        link("https://10.0.0.1/"),
    ]
    assert site_candidates(links, limit=5) == ()


def test_candidates_stop_at_the_limit():
    links = [link(f"https://site{n}.com/") for n in range(5)]
    assert [c.domain for c in site_candidates(links, limit=2)] == ["site0.com", "site1.com"]


# --- site names -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "site_name"),
    [
        ("Acme", "acme"),
        ("Acme Robotics", "Acme  Robotics"),
        ("Acme", "Acme, Inc."),
        ("Acme GmbH", "Acme"),
        ("Tufalabs", "Tufa Labs"),
        ("Modash.io", "Modash"),
        ("Steg.AI", "Steg AI"),
        ("G-Research", "G Research"),
    ],
)
def test_the_same_name_written_differently_matches(name, site_name):
    assert matching_site_name(name, ["Something Else", site_name], label="zzz") == site_name


@pytest.mark.parametrize(
    ("name", "site_name", "label"),
    [
        ("Odin", "ODIN Labs, Inc.", "useodin"),
        ("Neuralwatt", "Neuralwatt Cloud", "neuralwatt"),
        ("Valstad Shipworks", "Valstad", "valstad"),
    ],
)
def test_leading_words_match_only_when_the_domain_carries_them(name, site_name, label):
    assert matching_site_name(name, [site_name], label=label) == site_name
    assert matching_site_name(name, [site_name], label="unrelated") is None


@pytest.mark.parametrize(
    ("name", "site_name", "label"),
    [
        ("Acme", "TechCrunch", "techcrunch"),
        ("OysterHR", "Oyster", "oysterhr"),  # one word, not leading words
        ("Shared Context Lab", "Cue by Shared Context", "sharedcontextlab"),
        ("Neo", "Neo Robotics", "neorobotics"),  # too short to be distinctive alone
        ("Acme Robotics", "Acme Labs", "acme"),  # same length, different words
    ],
)
def test_different_names_do_not_match(name, site_name, label):
    assert matching_site_name(name, [site_name], label=label) is None


def test_a_name_with_nothing_to_compare_matches_nothing():
    assert name_keys("x") == frozenset()
    assert matching_site_name("x", ["x"], label="x") is None


# --- titles ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "Acme | Robots for farms",
        "Robots for farms - Acme",
        "Acme: robots for farms",
        "Home · Acme",
        "Acme",
    ],
)
def test_a_title_segment_that_is_the_name_matches(title):
    assert matching_title("Acme", title) == "Acme"


@pytest.mark.parametrize(
    "title",
    ["Acme Robotics | Home", "Robots-for-Acme", "Welcome to Acme", "Acme-ish | Home"],
)
def test_a_title_never_matches_by_prefix_or_inside_a_segment(title):
    assert matching_title("Acme", title) is None
