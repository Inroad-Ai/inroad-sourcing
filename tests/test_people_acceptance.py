"""Name, title and contact acceptance.
Precision over recall: doubtful input is refused with a reason, never
repaired - and protected or obfuscated addresses are never decoded."""

from __future__ import annotations

import ast
import random
from pathlib import Path

import pytest

import app.domain
import app.people
from app.domain.people import ChannelSubject, ProfileHost
from app.domain.people_acceptance import (
    ROLE_INBOX_LOCAL_PARTS,
    EmailRefusal,
    NameRejection,
    TitleRejection,
    accept_name,
    accept_title,
    classify_email,
    classify_profile_link,
    is_protected_email_markup,
)

# --- names ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ["Jane Doe", "Ana María López", "Jean-Luc Picard", "Seán O'Brien", "J. Smith", "JANE DOE"],
)
def test_plausible_names_are_accepted(raw):
    decision = accept_name(raw, company_aliases=("Acme",))
    assert decision.accepted
    assert decision.rejection is None


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("Jane", NameRejection.TOKEN_COUNT),
        ("Jane Mary Ann Lou Doe Smith", NameRejection.TOKEN_COUNT),
        ("Jo", NameRejection.LENGTH),
        ("Jane Doe 2", NameRejection.FORBIDDEN_CHARACTER),
        ("jane@acme.com", NameRejection.FORBIDDEN_CHARACTER),
        ("Smith, Jane", NameRejection.FORBIDDEN_CHARACTER),
        ("https://acme.com/jane", NameRejection.FORBIDDEN_CHARACTER),
        ("Our Team", NameRejection.HEADING),
        ("Meet the Team", NameRejection.HEADING),
        ("Board of Directors", NameRejection.HEADING),
        ("Advisory Board", NameRejection.HEADING),
        ("Leadership Team", NameRejection.HEADING),
        ("Cookie Policy", NameRejection.HEADING),
        ("Privacy Notice", NameRejection.HEADING),
        ("Terms of Use", NameRejection.HEADING),
        ("Cookie Settings", NameRejection.HEADING),
        ("Acme", NameRejection.TOKEN_COUNT),
        ("Acme Robotics", NameRejection.COMPANY_ALIAS),
        ("Acme Team", NameRejection.COMPANY_ALIAS),
        ("THE ACME ENGINEERING DEPARTMENT", NameRejection.ALL_CAPS),
        ("- -", NameRejection.TOO_FEW_LETTER_TOKENS),
    ],
)
def test_non_names_are_refused_with_reason(raw, reason):
    decision = accept_name(raw, company_aliases=("Acme", "Acme Robotics"))
    assert not decision.accepted
    assert decision.rejection is reason


# --- titles --------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["CEO", "Head Chef", "VP, Sales", "Co-founder & CTO", "Engineer"])
def test_titles_are_accepted(raw):
    assert accept_title(raw).accepted


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("A", TitleRejection.LENGTH),
        ("x" * 201, TitleRejection.LENGTH),
        ("Jane leads our team. She joined Acme.", TitleRejection.SENTENCE),
        (" ".join(["word"] * 12), TitleRejection.TOKEN_COUNT),
        ("John Smith", TitleRejection.NAME_LIKE),
        ("over £100bn", TitleRejection.MONEY),
        ("raised $40M", TitleRejection.MONEY),
    ],
)
def test_bad_titles_are_refused(raw, reason):
    decision = accept_title(raw)
    assert not decision.accepted
    assert decision.rejection is reason


# --- emails --------------------------------------------------------------------


def test_company_domain_personal_address_is_a_person_channel():
    decision = classify_email("Jane.Doe@acme.com", company_domain="acme.com")
    assert decision.subject is ChannelSubject.PERSON
    assert decision.value == "Jane.Doe@acme.com"
    assert decision.value_key == "jane.doe@acme.com"


def test_subdomain_address_counts_as_company_domain():
    decision = classify_email("jane@eu.acme.com", company_domain="www.acme.com")
    assert decision.subject is ChannelSubject.PERSON


@pytest.mark.parametrize("local", sorted(ROLE_INBOX_LOCAL_PARTS))
def test_role_inboxes_are_company_channels(local):
    decision = classify_email(f"{local}@acme.com", company_domain="acme.com")
    assert decision.subject is ChannelSubject.COMPANY


def test_plus_tagged_role_inbox_is_still_a_company_channel():
    assert (
        classify_email("press+eu@acme.com", company_domain="acme.com").subject
        is ChannelSubject.COMPANY
    )


@pytest.mark.parametrize(
    "raw",
    [
        "jane.doe@gmail.com",
        "jane@acme.co",  # different registrable domain
        "jane@notacme.com",  # suffix lookalike
        "jane@acme.com.evil.io",
        "jane@evilacme.com",
    ],
)
def test_other_domains_are_refused_and_not_stored(raw):
    decision = classify_email(raw, company_domain="acme.com")
    assert not decision.accepted
    assert decision.refusal is EmailRefusal.PERSONAL_DOMAIN
    assert decision.value is None and decision.value_key is None


def test_malformed_address_is_refused_not_repaired():
    decision = classify_email("jane [at] acme.com", company_domain="acme.com")
    assert decision.refusal is EmailRefusal.MALFORMED
    assert decision.value is None


def test_protected_card_yields_no_email_even_if_text_parses():
    decision = classify_email("jane@acme.com", company_domain="acme.com", protected_markup=True)
    assert decision.refusal is EmailRefusal.PROTECTED
    assert decision.value is None and decision.value_key is None


# --- protected / obfuscated markup -----------------------------------------------

PROTECTED = [
    '<a href="/cdn-cgi/l/email-protection#1c7d">[email&#160;protected]</a>',
    '<span class="__cf_email__" data-cfemail="1c7d7e">[email protected]</span>',
    "jane [at] acme [dot] com",
    "jane(at)acme.com",
    "jane {at} acme {dot} com",
    "jane <at> acme <dot> com",
    "jane AT acme DOT com",
    "jane at acme dot com",
    "jane&#64;acme.com",
    "jane&#x40;acme.com",
    "jane&commat;acme.com",
    '<a href="mailto:jane%40acme.com">Email</a>',
    "<a href=\"javascript:sendMail('jane','acme.com')\">Email</a>",
    '<span style="unicode-bidi: bidi-override; direction: rtl">moc.emca@enaj</span>',
]


@pytest.mark.parametrize("fragment", PROTECTED)
def test_protection_and_obfuscation_are_detected(fragment):
    assert is_protected_email_markup(fragment)


@pytest.mark.parametrize(
    "fragment",
    [
        '<a href="mailto:jane@acme.com">jane@acme.com</a>',
        "Jane Doe, Head of Data at Acme",
        "Ask us about data at scale",
        "<p>Jane leads platform at Acme.</p>",
    ],
)
def test_plainly_published_cards_are_not_flagged(fragment):
    assert not is_protected_email_markup(fragment)


def test_protection_detection_survives_random_case_and_spacing():
    rng = random.Random(64)
    for _ in range(300):
        at = rng.choice(["at", "AT", "At"])
        dot = rng.choice(["dot", "DOT", "Dot"])
        left, right = rng.choice([("[", "]"), ("(", ")"), ("{", "}")])
        space = " " * rng.randint(0, 2)
        text = f"jane{space}{left}{space}{at}{space}{right}{space}acme{left}{dot}{right}com"
        assert is_protected_email_markup(text)


def test_no_module_decodes_protected_emails():
    """Detection only: no people module may contain a Cloudflare decoder
    (the XOR-with-first-byte routine) or any de-obfuscation helper."""
    roots = [Path(app.domain.__file__).parent, Path(app.people.__file__).parent]
    sources = [p for root in roots for p in root.glob("**/*.py") if "people" in str(p)]
    assert sources
    for path in sources:
        tree = ast.parse(path.read_text())
        names = {
            node.name.lower()
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        assert not any("decode" in name or "deobfusc" in name for name in names), path
        assert "bytes.fromhex" not in path.read_text(), path


# --- profile links -------------------------------------------------------------


def test_profile_link_classification():
    decision = classify_profile_link("https://www.linkedin.com/in/jane-doe")
    assert decision.host is ProfileHost.LINKEDIN
    assert decision.value_key == "https://linkedin.com/in/jane-doe"
    assert not classify_profile_link("https://www.linkedin.com/company/acme").accepted
