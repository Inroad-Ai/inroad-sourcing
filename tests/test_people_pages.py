"""People page classification (DESIGN.md 6.1): whole segments and exact
anchor phrases only; careers, blog, press, customer and legal paths never."""

from __future__ import annotations

import pytest

from app.people.pages import PeoplePageKind as K
from app.people.pages import classify_people_page, follows_links


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://acme.test/leadership", K.LEADERSHIP),
        ("https://acme.test/about/management-team", K.LEADERSHIP),
        ("https://acme.test/company/founders", K.LEADERSHIP),
        ("https://acme.test/board-of-directors", K.BOARD),
        ("https://acme.test/about/advisory-board", K.ADVISORS),
        ("https://acme.test/team", K.TEAM),
        ("https://acme.test/our-people", K.TEAM),
        ("https://acme.test/about-us", K.ABOUT),
        ("https://acme.test/company", K.ABOUT),
    ],
)
def test_path_classification(url, kind):
    assert classify_people_page(url) is kind


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.test/careers/team",
        "https://acme.test/blog/our-team-offsite",
        "https://acme.test/blog/team",
        "https://acme.test/press/leadership",
        "https://acme.test/customers/team",
        "https://acme.test/teamwork-tips",
        "https://acme.test/pricing",
        "https://acme.test/",
        "https://acme.test/author/jane",
    ],
)
def test_never_people_pages(url):
    assert classify_people_page(url) is None


def test_anchor_text_is_an_exact_phrase():
    assert classify_people_page("https://acme.test/x", anchor_text=" Meet  the Team ") is K.TEAM
    assert classify_people_page("https://acme.test/x", anchor_text="Our board") is K.BOARD
    assert classify_people_page("https://acme.test/x", anchor_text="team of experts") is None
    assert classify_people_page("https://acme.test/jobs", anchor_text="Team") is None


def test_only_about_pages_are_followed_for_links():
    assert follows_links(K.ABOUT)
    assert not any(follows_links(kind) for kind in K if kind is not K.ABOUT)
