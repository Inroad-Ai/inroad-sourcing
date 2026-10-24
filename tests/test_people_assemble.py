"""Assembling page extractions into a PeopleBatch (DESIGN.md section 7):
Stage 1 identity rules across pages, the ambiguous-page rule, limits and
the batch contract."""

from __future__ import annotations

from app.domain.people import ChannelSubject, PeopleBatch
from app.domain.people_keys import name_key
from app.people.assemble import assemble_batch
from app.people.extract import extract_people
from tests.people_corpus import DOMAIN, TEAM_PAGE, card, grid, mailto, page
from tests.people_helpers import NOW


def extraction(html: str, path: str = "team"):
    return extract_people(
        html, page_url=f"https://{DOMAIN}/{path}", company_domain=DOMAIN, company_aliases=("Acme",)
    )


def test_a_team_page_assembles_into_a_valid_batch():
    assembly = assemble_batch(DOMAIN, [extraction(TEAM_PAGE)], observed_at=NOW, max_people=100)
    batch = assembly.batch
    assert isinstance(batch, PeopleBatch) and batch.domain == DOMAIN
    assert len(batch.people) == 7
    assert assembly.counters.people_accepted == 7
    assert assembly.counters.channels_accepted == 3  # two emails + one profile


def test_ambiguous_page_creates_no_contact_association_for_anyone():
    html = page(
        grid(
            card("John Smith", "Software Engineer", extra=mailto(f"js@{DOMAIN}")),
            card("John Smith", "Account Executive"),
            card("Jane Doe", "CEO", extra=mailto(f"jane@{DOMAIN}")),
        )
    )
    assembly = assemble_batch(DOMAIN, [extraction(html)], observed_at=NOW, max_people=100)
    (jane,) = assembly.batch.people
    assert jane.display_name == "Jane Doe"
    assert jane.channels == ()  # same page held an ambiguous name
    assert assembly.counters.ambiguous_identity == 1
    assert assembly.counters.channels_dropped_ambiguous_page == 2


def test_ambiguity_on_one_page_leaves_other_pages_channels_alone():
    ambiguous = page(
        grid(
            card("John Smith", "Engineer"), card("John Smith", "Sales Lead"), card("Kim Lee", "CFO")
        )
    )
    clean = page(
        grid(card("Jane Doe", "CEO", extra=mailto(f"jane@{DOMAIN}")), card("Ola Nordmann", "CTO"))
    )
    assembly = assemble_batch(
        DOMAIN,
        [extraction(ambiguous, "about"), extraction(clean, "leadership")],
        observed_at=NOW,
        max_people=100,
    )
    jane = next(p for p in assembly.batch.people if p.display_name == "Jane Doe")
    assert [c.value_key for c in jane.channels] == [f"jane@{DOMAIN}"]


def test_cross_page_conflicting_functions_reject_the_name():
    first = page(grid(card("John Smith", "Software Engineer"), card("Jane Doe", "CEO")))
    second = page(grid(card("John Smith", "Sales Director"), card("Ola Nordmann", "CTO")))
    assembly = assemble_batch(
        DOMAIN,
        [extraction(first, "team"), extraction(second, "about")],
        observed_at=NOW,
        max_people=100,
    )
    assert name_key("John Smith") not in {p.name_key for p in assembly.batch.people}


def test_people_cap_is_a_limit_not_a_silent_truncation():
    assembly = assemble_batch(DOMAIN, [extraction(TEAM_PAGE)], observed_at=NOW, max_people=3)
    assert len(assembly.batch.people) == 3 and assembly.limit_hit
    assert assembly.counters.people_over_limit == 4


def test_company_inbox_merges_across_pages_and_never_collides_with_a_person():
    one = page(
        grid(
            card("Jane Doe", "Head of PR", extra=mailto(f"press@{DOMAIN}")),
            card("Ola Nordmann", "CTO"),
        )
    )
    two = page(
        grid(
            card("Kim Lee", "Head of Communications", extra=mailto(f"press@{DOMAIN}")),
            card("Mei Chen", "CFO"),
        )
    )
    assembly = assemble_batch(
        DOMAIN, [extraction(one, "team"), extraction(two, "about")], observed_at=NOW, max_people=100
    )
    (inbox,) = assembly.batch.company_channels
    assert inbox.subject is ChannelSubject.COMPANY
    assert {ref.page_url for ref in inbox.evidence} == {
        f"https://{DOMAIN}/team",
        f"https://{DOMAIN}/about",
    }


def test_assembly_is_deterministic_under_page_order():
    pages = [
        extraction(TEAM_PAGE, "team"),
        extraction(page(grid(card("Kim Lee", "CFO"), card("Mei Chen", "COO"))), "about"),
    ]
    forward = assemble_batch(DOMAIN, pages, observed_at=NOW, max_people=100)
    backward = assemble_batch(DOMAIN, list(reversed(pages)), observed_at=NOW, max_people=100)
    assert forward.batch == backward.batch


def test_a_page_holding_an_ambiguous_name_is_downgraded_and_never_complete():
    from app.people.extract import PageCompleteness

    html = page(
        grid(
            card("John Smith", "Engineer"),
            card("John Smith", "Sales Lead"),
            card("Jane Doe", "CEO"),
        )
    )
    assembly = assemble_batch(DOMAIN, [extraction(html)], observed_at=NOW, max_people=100)
    assert assembly.page_states[f"https://{DOMAIN}/team"] is PageCompleteness.AMBIGUOUS
    assert not assembly.batch.pages[0].complete
