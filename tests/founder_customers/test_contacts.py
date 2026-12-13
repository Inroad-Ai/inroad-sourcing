"""Step 7, sourcing's half: how to reach each customer, from pages already
read. No network and no model."""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from app.pipelines.founder_customers.core.state import SearchState
from app.pipelines.founder_customers.shared.page_links import contact_link, join_link
from app.pipelines.founder_customers.steps.contacts.rules import contact_for
from app.pipelines.founder_customers.steps.contacts.stage import ContactStage
from app.pipelines.founder_customers.steps.research.page_text import PageText, from_html
from tests.founder_customers.test_research import brief, customer

HOME = "https://acme.example/"


def soup(body: str) -> BeautifulSoup:
    return BeautifulSoup(body, "html.parser")


@pytest.mark.parametrize(
    ("body", "link"),
    [
        ('<a href="/contact-us">Write</a>', "https://acme.example/contact-us"),
        ('<a href="/en/contact/#form">x</a>', "https://acme.example/en/contact/"),
        ('<a href="/reach">Contact us</a>', "https://acme.example/reach"),
        # A clear path wins over text, whatever the order.
        (
            '<a href="/reach">Contact</a><a href="/contact">Say hi</a>',
            "https://acme.example/contact",
        ),
        ('<a href="https://other.example/contact">Contact</a>', ""),
        ('<a href="/blog/contact-lenses">Contact lenses</a>', ""),
        ('<a href="mailto:jo@acme.example">Contact us</a>', ""),
        ('<a href="/cdn-cgi/l/email-protection">Contact us</a>', ""),
        ('<a href="http://[broken">Contact</a>', ""),
    ],
)
def test_the_contact_page_is_the_sites_own(body, link):
    assert contact_link(soup(body), HOME) == link


@pytest.mark.parametrize(
    ("body", "link"),
    [
        ('<a href="https://discord.gg/abc">Chat</a>', "https://discord.gg/abc"),
        ('<a href="/membership">Become a member</a>', "https://acme.example/membership"),
        (
            '<a href="https://www.meetup.com/sre-x/events/1/">Next</a>'
            '<a href="https://www.meetup.com/sre-x/">Us</a>',
            "https://www.meetup.com/sre-x/",
        ),
        ('<a href="https://www.meetup.com/find/">Meetup</a>', ""),
        ('<a href="/jobs">Join our team</a>', ""),
    ],
)
def test_a_join_link_is_an_invite_or_says_join(body, link):
    assert join_link(soup(body), HOME) == link


def test_a_telegram_share_button_is_not_an_invite():
    share = '<a href="https://t.me/share/url?url=https%3A%2F%2Facme.example">Telegram</a>'
    assert join_link(soup(share), HOME) == ""
    group = share + '<a href="https://t.me/acmegroup">Telegram</a>'
    assert join_link(soup(group), HOME) == "https://t.me/acmegroup"


def test_reading_a_page_keeps_its_links_even_from_the_footer():
    read = from_html('<footer><a href="/contact">Contact</a></footer>', HOME)
    assert read.contact_url == "https://acme.example/contact"


def test_a_business_is_reached_by_contact_page_then_phone():
    cafe = customer("Cafe", kind="place", phone="+1 415")
    found = contact_for(cafe, [PageText(HOME), PageText(HOME, contact_url=HOME + "contact")])
    assert (found.route, found.link) == ("contact_form", HOME + "contact")
    assert contact_for(cafe, []).route == "phone"
    assert contact_for(customer("Acme"), []).route == "none"


def test_a_group_is_joined_and_a_person_has_a_profile():
    group = customer("Docker Lahore", kind="community")
    assert contact_for(group, [PageText(HOME, join_url="https://discord.gg/x")]).link == (
        "https://discord.gg/x"
    )
    assert (contact_for(group, []).route, contact_for(group, []).link) == ("join_link", group.url)
    person = customer("Nana", kind="person")
    assert (contact_for(person, []).route, contact_for(person, []).link) == ("profile", person.url)
    assert contact_for(customer("Nana", kind="person", url=None), []).route == "none"


async def test_the_stage_names_no_person_and_counts_who_can_be_reached():
    acme, beta = customer("Acme"), customer("Beta")
    state = SearchState(brief=brief(), customers=[acme, beta])
    state.pages = {acme.url: [PageText(acme.url, contact_url=acme.url + "/contact")]}
    await ContactStage().run(state)
    assert [c.contact.route for c in state.customers] == ["contact_form", "none"]
    assert all(c.contact.person is None for c in state.customers)
    assert state.usage["customers_with_contact"] == 1
