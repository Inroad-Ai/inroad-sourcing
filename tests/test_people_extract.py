"""Deterministic people extraction (DESIGN.md 6.2): what is read, and every
negative named in the Stage 3 brief - testimonials, customers, investors,
authors, ambiguous identities, protected and lookalike emails, phone
numbers, unattributed channels and metadata-only claims."""

from __future__ import annotations

import pytest

from app.domain.people import (
    MAX_EXCERPT_CHARS,
    AffiliationKind,
    ChannelKind,
    ChannelOrigin,
    ChannelSubject,
    ExtractionMethod,
)
from app.domain.people_keys import name_key
from app.people.extract import ExtractionLimits, extract_people, read_directives, site_names
from tests.people_corpus import (
    DOMAIN,
    TEAM_PAGE,
    card,
    grid,
    json_ld,
    link,
    mailto,
    page,
)

URL = f"https://{DOMAIN}/team"


def extract(html: str, **kwargs):
    return extract_people(
        html, page_url=URL, company_domain=DOMAIN, company_aliases=("Acme",), **kwargs
    )


def by_name(result):
    return {candidate.display_name: candidate for candidate in result.candidates}


# --- positives ---------------------------------------------------------------


def test_team_board_and_advisor_sections():
    result = extract(TEAM_PAGE)
    people = by_name(result)
    assert {name: c.kind for name, c in people.items()} == {
        "Jane Doe": AffiliationKind.STAFF,
        "Ola Nordmann": AffiliationKind.STAFF,
        "Ana María López": AffiliationKind.STAFF,
        "Kofi Mensah": AffiliationKind.BOARD,
        "Mei Chen": AffiliationKind.BOARD,
        "Ravi Patel": AffiliationKind.ADVISOR,
        "Sara Berg": AffiliationKind.ADVISOR,
    }
    assert people["Jane Doe"].title == "Chief Executive Officer"
    assert result.complete and result.counters.card_sets == 3
    assert result.listed_name_keys == {name_key(name) for name in people}


def test_published_channels_are_attributed_to_their_card():
    jane = by_name(extract(TEAM_PAGE))["Jane Doe"]
    channels = {(c.kind, c.value_key, c.origin) for c in jane.channels}
    assert channels == {
        (ChannelKind.EMAIL, f"jane@{DOMAIN}", ChannelOrigin.PAGE_MAILTO),
        (
            ChannelKind.PROFILE_LINK,
            "https://linkedin.com/in/jane-doe-acme",
            ChannelOrigin.PAGE_LINK,
        ),
    }


def test_evidence_is_short_grounded_and_tied_to_the_revision():
    result = extract(TEAM_PAGE)
    for candidate in result.candidates:
        evidence = candidate.evidence
        assert evidence.page_url == URL
        assert evidence.revision_hash == result.revision_hash
        assert evidence.method is ExtractionMethod.REPEATED_CARD
        assert 0 < len(evidence.excerpt) <= MAX_EXCERPT_CHARS
        assert candidate.display_name in evidence.excerpt


def test_excerpt_never_carries_a_biography():
    bio = "Jane grew up in a small town, studied physics and loves sailing. " * 5
    html = page(
        grid(
            card("Jane Doe", "CEO", extra=f"<p>{bio}</p>"),
            card("Ola Nordmann", "CTO", extra=f"<p>{bio}</p>"),
        )
    )
    for candidate in extract(html).candidates:
        assert "sailing" not in candidate.evidence.excerpt


def test_json_ld_people_and_organization_staff():
    html = page(
        "<p>About</p>",
        head=json_ld(
            {"@type": "Person", "name": "Jane Doe", "jobTitle": "CEO", "email": f"jane@{DOMAIN}"},
            {
                "@type": "Organization",
                "name": "Acme",
                "founder": [{"@type": "Person", "name": "Ola Nordmann", "jobTitle": "CTO"}],
            },
        ),
    )
    result = extract(html)
    people = by_name(result)
    assert set(people) == {"Jane Doe", "Ola Nordmann"}
    assert people["Jane Doe"].evidence.method is ExtractionMethod.JSONLD_PERSON
    assert [c.value_key for c in people["Jane Doe"].channels] == [f"jane@{DOMAIN}"]


def test_microdata_people_in_a_board_section():
    html = page(
        "<h2>Board of Directors</h2>"
        '<div itemscope itemtype="https://schema.org/Person">'
        '<span itemprop="name">Kofi Mensah</span><span itemprop="jobTitle">Chair</span></div>'
    )
    (candidate,) = extract(html).candidates
    assert candidate.kind is AffiliationKind.BOARD
    assert candidate.evidence.method is ExtractionMethod.MICRODATA_PERSON


def test_role_inbox_in_a_card_is_a_company_channel():
    html = page(
        grid(
            card("Jane Doe", "Head of Communications", extra=mailto(f"press@{DOMAIN}")),
            card("Ola Nordmann", "CTO"),
        )
    )
    result = extract(html)
    assert by_name(result)["Jane Doe"].channels == ()
    (inbox,) = result.company_channels
    assert inbox.subject is ChannelSubject.COMPANY and inbox.value_key == f"press@{DOMAIN}"


# --- negatives ---------------------------------------------------------------


@pytest.mark.parametrize(
    "heading", ["Our Investors", "Backed by", "Customers", "What our customers say", "Speakers"]
)
def test_excluded_sections_yield_nobody(heading):
    html = page(grid(card("Jane Doe", "Partner"), card("Ola Nordmann", "CEO"), heading=heading))
    assert extract(html).candidates == ()


@pytest.mark.parametrize("wrapper", ["blockquote", "figure", "footer", "nav", "aside", "header"])
def test_excluded_regions_yield_nobody(wrapper):
    html = page(
        f"<{wrapper}>{grid(card('Jane Doe', 'CEO'), card('Ola Nordmann', 'CTO'))}</{wrapper}>"
    )
    assert extract(html).candidates == ()


@pytest.mark.parametrize(
    "cls", ["testimonial", "customer-quote", "review", "author-box", "post-card"]
)
def test_excluded_classes_yield_nobody(cls):
    html = page(grid(card("Jane Doe", "CEO", cls=cls), card("Ola Nordmann", "CTO", cls=cls)))
    assert extract(html).candidates == ()


def test_a_lone_card_is_never_a_person():
    assert extract(page(grid(card("Jane Doe", "CEO")))).candidates == ()


def test_a_grid_without_role_titles_is_not_a_team():
    html = page(grid(card("Smart Reports", "Generate reports quickly"), card("Fast Sync", "Sync")))
    assert extract(html).candidates == ()


def test_article_authors_are_never_people():
    html = page(
        "<p>Post</p>",
        head=json_ld(
            {"@type": "BlogPosting", "headline": "Our year"},
            {"@type": "Person", "name": "Jane Doe", "jobTitle": "CEO"},
        ),
    )
    assert extract(html).candidates == ()


def test_json_ld_person_working_elsewhere_is_dropped():
    html = page(
        "<p>x</p>",
        head=json_ld(
            {"@type": "Person", "name": "Jane Doe", "jobTitle": "CEO", "worksFor": "Globex Inc."},
            {
                "@type": "Person",
                "name": "Ola Nordmann",
                "jobTitle": "CTO",
                "worksFor": "Acme, Inc.",
            },
        ),
    )
    assert set(by_name(extract(html))) == {"Ola Nordmann"}


def test_metadata_alone_is_not_a_claim():
    html = page(
        "<p>Welcome</p>",
        head='<meta name="author" content="Jane Doe">'
        '<meta property="og:title" content="Jane Doe, CEO">',
    )
    assert extract(html).candidates == ()


@pytest.mark.parametrize(
    "protected",
    [
        '<a href="/cdn-cgi/l/email-protection#a1b2">[email&#160;protected]</a>',
        "<span>jane [at] acme [dot] test</span>",
        '<a href="mailto:jane%40acme.test">Email</a>',
    ],
)
def test_protected_or_obfuscated_emails_are_refused(protected):
    html = page(grid(card("Jane Doe", "CEO", extra=protected), card("Ola Nordmann", "CTO")))
    result = extract(html)
    assert by_name(result)["Jane Doe"].channels == ()
    assert result.counters.channels_refused_protected == 1


@pytest.mark.parametrize(
    "address", ["jane@gmail.com", "jane@acme-test.com", "jane@acme.test.evil.io"]
)
def test_personal_and_lookalike_domains_are_refused(address):
    html = page(grid(card("Jane Doe", "CEO", extra=mailto(address)), card("Ola Nordmann", "CTO")))
    result = extract(html)
    assert by_name(result)["Jane Doe"].channels == ()
    assert result.counters.channels_refused_personal_domain >= 1


def test_phone_numbers_are_never_read():
    html = page(
        grid(
            card("Jane Doe", "CEO", extra='<a href="tel:+15555550100">+1 555 555 0100</a>'),
            card("Ola Nordmann", "CTO"),
        )
    )
    jane = by_name(extract(html))["Jane Doe"]
    assert jane.channels == ()
    assert "555" not in jane.evidence.excerpt


def test_an_address_outside_every_card_is_unattributed():
    html = page(
        grid(card("Jane Doe", "CEO"), card("Ola Nordmann", "CTO"))
        + f"<p>Questions? Write to kim@{DOMAIN}</p>"
    )
    result = extract(html)
    assert all(c.channels == () for c in result.candidates)
    assert result.counters.channels_unattributed == 1


def test_guessing_is_impossible_names_never_become_addresses():
    result = extract(page(grid(card("Jane Doe", "CEO"), card("Ola Nordmann", "CTO"))))
    assert all(candidate.channels == () for candidate in result.candidates)
    assert result.company_channels == ()


def test_a_card_holding_several_people_is_not_a_card():
    double = '<div class="member"><h3>Jane Doe</h3><h3>Ola Nordmann</h3><p>CEO</p></div>'
    html = page(f'<div class="grid">{double}{double}</div>')
    assert extract(html).candidates == ()


def test_company_name_is_never_a_person():
    html = page(grid(card("Acme Labs", "Engineering Team"), card("Acme Robotics", "Hardware Lead")))
    assert extract(html).candidates == ()


# --- page properties ---------------------------------------------------------


def test_revision_identity_ignores_markup_noise():
    noisy = TEAM_PAGE.replace("<title>Team</title>", "<title>Team</title><!-- cache 9f3 -->")
    assert extract(noisy).revision_hash == extract(TEAM_PAGE).revision_hash
    changed = TEAM_PAGE.replace("VP Engineering", "SVP Engineering")
    assert extract(changed).revision_hash != extract(TEAM_PAGE).revision_hash


def test_truncated_or_capped_pages_are_incomplete():
    assert not extract(
        TEAM_PAGE, limits=ExtractionLimits(max_html_chars=len(TEAM_PAGE) - 10)
    ).complete
    capped = extract(TEAM_PAGE, limits=ExtractionLimits(max_candidates=2))
    assert capped.limit_hit and not capped.complete and len(capped.candidates) == 2


def test_a_page_without_people_is_incomplete_and_empty():
    result = extract(page("<p>We build things.</p>"))
    assert result.candidates == () and not result.complete


def test_read_directives_and_site_names():
    html = page(
        "",
        head='<meta name="robots" content="noindex, nofollow">'
        '<meta name="InroadSourcingBot" content="noarchive">'
        '<meta property="og:site_name" content="Acme">',
    )
    assert read_directives(html) == {"noindex", "nofollow", "noarchive"}
    assert site_names(html) == ("Acme",)


def test_people_extraction_never_keeps_page_content():
    result = extract(TEAM_PAGE)
    stored = repr(result)
    assert "<h3>" not in stored and "<div" not in stored
    _ = link  # imported for corpus completeness


def test_a_capitalised_obfuscated_address_is_not_mistaken_for_a_name():
    html = page(
        grid(
            card("Jane Doe", "CEO", extra="<span>Jane [AT] Acme [DOT] Test</span>"),
            card("Ola Nordmann", "CTO"),
        )
    )
    result = extract(html)
    assert by_name(result)["Jane Doe"].channels == ()
    assert result.counters.channels_refused_protected == 1


# --- completeness states (Stage 4) ---------------------------------------------------


def test_completeness_states():
    from app.people.extract import PageCompleteness as S

    assert extract(TEAM_PAGE).state is S.CONFIDENT
    assert extract(TEAM_PAGE, limits=ExtractionLimits(max_html_chars=200)).state is S.TRUNCATED
    assert extract(TEAM_PAGE, limits=ExtractionLimits(max_candidates=1)).state is S.TRUNCATED
    assert extract(page("<p>We build things.</p>")).state is S.UNSUPPORTED_LAYOUT
    rejected = page("", head=json_ld({"@type": "Person", "name": "Acme", "jobTitle": "CEO"}))
    assert extract(rejected).state is S.ZERO_ACCEPTED
    for html in (TEAM_PAGE, page("<p>x</p>")):
        result = extract(html)
        assert result.complete is (result.state is S.CONFIDENT)


# --- the company's own leaders under a "board" heading ----------------------------------------


def _two(first: str, second: str, role: str) -> tuple[str, str]:
    return card(first, role), card(second, role)


def test_management_board_and_the_headings_after_it_are_staff():
    html = page(
        grid(*_two("Jane Doe", "Ola Nordmann", "CTO"), heading="Management Board")
        + grid(*_two("Ana Lopez", "Kofi Mensah", "Head of Sales"), heading="Global Leadership")
        + grid(*_two("Mei Chen", "Ravi Patel", "Country Manager"), heading="Country Managers")
    )
    people = by_name(extract(html))
    assert len(people) == 6
    assert {c.kind for c in people.values()} == {AffiliationKind.STAFF}


def test_executive_board_is_staff():
    html = page(grid(*_two("Jane Doe", "Ola Nordmann", "CEO"), heading="Executive Board"))
    assert {c.kind for c in by_name(extract(html)).values()} == {AffiliationKind.STAFF}


@pytest.mark.parametrize(
    "heading",
    [
        "Board of Directors",
        "Supervisory Board",
        "Our Board",
        "Board Members",
        "Non-Executive Board",
    ],
)
def test_real_boards_stay_board(heading):
    html = page(grid(*_two("Jane Doe", "Ola Nordmann", "Chair"), heading=heading))
    assert {c.kind for c in by_name(extract(html)).values()} == {AffiliationKind.BOARD}


@pytest.mark.parametrize("heading", ["Advisors", "Advisory Board", "Advisory Council"])
def test_advisory_boards_stay_advisors(heading):
    html = page(grid(*_two("Jane Doe", "Ola Nordmann", "Advisor"), heading=heading))
    assert {c.kind for c in by_name(extract(html)).values()} == {AffiliationKind.ADVISOR}


def test_a_board_is_not_staff_just_because_a_later_heading_is_not_a_board():
    html = page(
        grid(*_two("Jane Doe", "Ola Nordmann", "Chair"), heading="Board of Directors")
        + grid(*_two("Ana Lopez", "Kofi Mensah", "Engineer"), heading="Global Leadership")
    )
    kinds = {name: c.kind for name, c in by_name(extract(html)).items()}
    assert kinds["Jane Doe"] is AffiliationKind.BOARD
    assert kinds["Ana Lopez"] is AffiliationKind.STAFF
