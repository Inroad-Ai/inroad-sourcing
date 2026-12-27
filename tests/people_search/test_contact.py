"""links.contact: only a public contact page already linked on a page read, of
the organization that named the person or of the person's own site. Never an
address or a number, and no extra page is read for it."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.pipelines.people_search.core.state import Hit
from app.pipelines.people_search.schemas.search import FoundPerson
from app.pipelines.people_search.steps.gates import rules as gate_rules
from app.pipelines.people_search.steps.pages.prompt import NamedPerson
from app.pipelines.people_search.steps.pages.rules import to_person

READ_AT = datetime(2026, 12, 16, tzinfo=UTC)
TEAM = Hit(
    "https://acme.example.com/team", "acme.example.com", "Our team | Acme", "", "company_site"
)
EVENT = Hit("https://lu.ma/night", "lu.ma", "Night: speakers", "", "event")
LINE = "Ayesha Khan is Head of Product.\n\n"


def contact_of(hit: Hit, page: str) -> str | None:
    named = NamedPerson(name="Ayesha Khan", title="Head of Product", page=1)
    person = to_person(named, hit, LINE + page, seen_at=READ_AT, max_quote_chars=300)
    assert person is not None
    return person.links.contact


@pytest.mark.parametrize(
    "link",
    [
        "[Contact](/contact)",
        "[Contact us](https://www.acme.example.com/reach)",
        "[Get in touch](/hello)",
        "[Write to the team](/contact-us)",
    ],
)
def test_a_contact_page_of_the_organization_is_kept(link):
    assert (contact_of(TEAM, link) or "").startswith("https://")


@pytest.mark.parametrize(
    "link",
    [
        "[Contact](mailto:team@example.com)",
        "[Contact](tel:+920000000)",
        "[Contact](https://elsewhere.example.org/contact)",
        "[Contact](https://www.linkedin.com/company/acme/contact)",
        "[Contact](/contact?utm_source=team)",
        "[Contact](https://acme.example.com/c/ayesha@example.com)",
        "[Contact lenses guide](/blog/lenses)",
        "[About](/about)",
    ],
)
def test_anything_else_is_not_a_contact_page(link):
    assert contact_of(TEAM, link) is None


def test_the_platform_of_an_event_page_is_not_the_persons_contact():
    assert contact_of(EVENT, "[Contact us](/contact)") is None


def test_the_contact_page_of_the_persons_own_site_is_kept():
    page = (
        "[Ayesha Khan](https://ayeshakhan.example.com) "
        "[Get in touch](https://ayeshakhan.example.com/contact)"
    )
    assert contact_of(EVENT, page) == "https://ayeshakhan.example.com/contact"


def test_merged_repeats_keep_the_contact_page():
    first = FoundPerson(name="Ayesha Khan")
    second = FoundPerson(name="Ayesha Khan")
    second.links.contact = "https://acme.example.com/contact"
    gate_rules.merge(first, second)
    assert first.links.contact == second.links.contact
