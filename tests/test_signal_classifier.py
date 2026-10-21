"""The deterministic classifier and company aliases (app/signals/classifier.py,
aliases.py). Positive cases per rule family, and - more importantly - the
negatives: mentions, other subjects, hedges, quotations, vague claims."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.domain.signals import (
    ClaimRole,
    DatePrecision,
    EventDateBasis,
    EvidenceKind,
    ParticipantBasis,
    PublishedAt,
    PublishedAtSource,
    SignalType,
)
from app.signals.aliases import CompanyAliases
from app.signals.classifier import TextBlock, classify

ACME = CompanyAliases.build("acme.com", ["Acme Inc."])
PUBLISHED = PublishedAt(datetime(2026, 10, 13, 9, tzinfo=UTC), PublishedAtSource.FEED_PUBLISHED)


def run(
    text: str, *, kind=EvidenceKind.BODY_TEXT, first_party=True, aliases=ACME, published=PUBLISHED
):
    return classify(
        [TextBlock(kind, text)], aliases=aliases, first_party=first_party, published_at=published
    )


def only(text: str, **kwargs):
    result = run(text, **kwargs)
    assert len(result.claims) == 1, (text, result.claims)
    return result.claims[0]


def none(text: str, **kwargs):
    result = run(text, **kwargs)
    assert result.claims == [], (text, result.claims)
    return result


# --- first person (company's own site) -----------------------------------------------


@pytest.mark.parametrize(
    ("text", "signal_type", "role", "subject"),
    [
        ("We raised $40M in Series B funding.", SignalType.FUNDING, None, "series b"),
        ("We've closed our $12 million seed round.", SignalType.FUNDING, None, "seed round"),
        ("Today we are announcing our $40M Series B.", SignalType.FUNDING, None, "series b"),
        (
            "We have acquired Initech Labs.",
            SignalType.ACQUISITION,
            ClaimRole.ACQUIRER,
            "Initech Labs",
        ),
        ("We've been acquired by Globex.", SignalType.ACQUISITION, ClaimRole.ACQUIRED, "Globex"),
        (
            "We're thrilled to welcome Jane Doe as our new Chief Technology Officer.",
            SignalType.LEADERSHIP_CHANGE,
            ClaimRole.JOINED,
            "Jane Doe",
        ),
        (
            "We have appointed Sam Lee as CFO.",
            SignalType.LEADERSHIP_CHANGE,
            ClaimRole.JOINED,
            "Sam Lee",
        ),
        (
            "Priya Shah joined us as VP of Engineering.",
            SignalType.LEADERSHIP_CHANGE,
            ClaimRole.JOINED,
            "Priya Shah",
        ),
        (
            "Our CFO, Bo Li, is stepping down after six years.",
            SignalType.LEADERSHIP_CHANGE,
            ClaimRole.DEPARTED,
            "Bo Li",
        ),
        ("We're hiring 200 engineers in Lisbon.", SignalType.HIRING_ANNOUNCEMENT, None, "200"),
        ("We plan to hire 1,500 people this year.", SignalType.HIRING_ANNOUNCEMENT, None, "1500"),
        ("We've opened a new office in Berlin.", SignalType.EXPANSION, None, "Berlin"),
        ("We are expanding into Japan.", SignalType.EXPANSION, None, "Japan"),
        (
            "We've partnered with Globex Corp to bring payments to retail.",
            SignalType.PARTNERSHIP,
            None,
            "Globex Corp",
        ),
        (
            "We're excited to announce a strategic partnership with Initech.",
            SignalType.PARTNERSHIP,
            None,
            "Initech",
        ),
        (
            "We just launched Acme Flow, our workflow engine.",
            SignalType.PRODUCT_LAUNCH,
            None,
            "Acme Flow",
        ),
        (
            "We've made the difficult decision to lay off 10% of our team.",
            SignalType.LAYOFF,
            None,
            "",
        ),
    ],
)
def test_first_person_statements(text, signal_type, role, subject):
    claim = only(text)
    assert (claim.signal_type, claim.role, claim.claim_subject) == (signal_type, role, subject)
    assert claim.basis is ParticipantBasis.FIRST_PERSON_STATEMENT
    assert claim.matched_alias is None
    kind, excerpt, rule = claim.excerpts[0]
    assert kind is EvidenceKind.BODY_TEXT and excerpt in text and rule


def test_first_person_never_counts_off_the_companys_site():
    none("We raised $40M in Series B funding.", first_party=False)


@pytest.mark.parametrize(
    "text",
    [
        # mentions and other subjects
        "Our customer Globex raised $10M with help from Acme.",
        "We helped Globex raise $10M.",
        "Globex raises $10M Series A.",
        "Congratulations to Initech on being acquired by Globex.",
        # hedges, conditions, hearsay
        "If we raised a Series B, we would hire faster.",
        "We could have raised $40M.",
        "Reportedly, we raised $40M.",
        "We expect to raise a Series B next year.",
        # quotation: someone else's words on our site
        '"We raised our Series A after switching to Acme," says the Globex CEO.',
        "“We’ve partnered with Acme for years,” says Initech.",
        # vague or negated
        "We raised awareness of data privacy.",
        "We have not raised any outside capital.",
        "We launched our new dashboard.",
        "We're hiring!",
        "We are hiring engineers.",
        "We launched The Next Chapter.",  # not a product name
        # the company as its own counterparty
        "We've partnered with Acme to grow.",
    ],
)
def test_first_person_refusals(text):
    none(text)


# --- named subject ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "signal_type", "role", "subject"),
    [
        ("Acme raises $40M Series B", SignalType.FUNDING, None, "series b"),
        ("Acme, the workflow company, raises $40M", SignalType.FUNDING, None, "$40m"),
        ("Acme Inc. secures $5 million seed round", SignalType.FUNDING, None, "seed round"),
        ("Acme acquires Initech", SignalType.ACQUISITION, ClaimRole.ACQUIRER, "Initech"),
        ("Acme is acquired by Globex", SignalType.ACQUISITION, ClaimRole.ACQUIRED, "Globex"),
        ("Globex acquires Acme", SignalType.ACQUISITION, ClaimRole.ACQUIRED, "Globex"),
        (
            "Acme appoints Jane Doe as CTO",
            SignalType.LEADERSHIP_CHANGE,
            ClaimRole.JOINED,
            "Jane Doe",
        ),
        ("Acme names new CFO Sam Lee", SignalType.LEADERSHIP_CHANGE, ClaimRole.JOINED, "Sam Lee"),
        (
            "Acme CEO John Smith to step down",
            SignalType.LEADERSHIP_CHANGE,
            ClaimRole.DEPARTED,
            "John Smith",
        ),
        ("Acme to hire 500 in Ireland", SignalType.HIRING_ANNOUNCEMENT, None, "500"),
        ("Acme opens new engineering office in Lisbon", SignalType.EXPANSION, None, "Lisbon"),
        ("Acme expands into Brazil", SignalType.EXPANSION, None, "Brazil"),
        ("Acme partners with Globex", SignalType.PARTNERSHIP, None, "Globex"),
        (
            "Acme and Initech announce strategic partnership",
            SignalType.PARTNERSHIP,
            None,
            "Initech",
        ),
        ("Acme launches Acme Flow", SignalType.PRODUCT_LAUNCH, None, "Acme Flow"),
        ("Acme lays off 120 employees", SignalType.LAYOFF, None, ""),
        ("Acme cuts 10% of staff", SignalType.LAYOFF, None, ""),
    ],
)
def test_named_subject_headlines(text, signal_type, role, subject):
    claim = only(text, kind=EvidenceKind.TITLE)
    assert (claim.signal_type, claim.role, claim.claim_subject) == (signal_type, role, subject)
    assert claim.basis is ParticipantBasis.NAMED_SUBJECT
    assert claim.matched_alias == "Acme"


@pytest.mark.parametrize(
    "text",
    [
        "Acme cuts prices for startups",  # "cuts" without staff is not a layoff
        "acme raises $40M",  # not capitalized: not the proper noun
        "Acmecorp raises $40M",  # not the whole word
        "Why Acme raises the bar for workflows",  # alias not the subject
        "Acme raises awareness",  # no amount, no round
        "Acme acquires Acme",  # the company is not its own counterparty
        "Acme launches today",  # not a product name
    ],
)
def test_named_subject_refusals(text):
    none(text, kind=EvidenceKind.TITLE)


def test_common_word_aliases_are_refused_for_named_subjects():
    aliases = CompanyAliases.build("linear.app", ["Linear"])
    assert aliases.usable == ()
    assert "linear" in aliases.refused
    none("Linear raises $35M Series B", kind=EvidenceKind.TITLE, aliases=aliases)
    # ...but its own first-person statement still counts
    assert only("We raised $35M in Series B funding.", aliases=aliases)


def test_aliases_strip_suffixes_and_prefer_the_longest():
    aliases = CompanyAliases.build(
        "acmerobotics.com", ["Acme Robotics Inc.", "Acme Robotics Blog", "Acme"]
    )
    assert aliases.usable[0] == "Acme Robotics"
    assert "acmerobotics" in [a.lower() for a in aliases.usable]


def test_event_language_without_a_participant_is_reported():
    result = none("Globex raises $10M Series A.")
    assert result.participant_not_established is True
    assert none("A quiet week in the office.").participant_not_established is False


# --- event dates ---------------------------------------------------------------------------


def test_today_dates_the_event_to_the_publication_day():
    claim = only("Today we announced our $40M Series B.")
    assert claim.event_date is not None
    assert claim.event_date.basis is EventDateBasis.RELATIVE_TO_PUBLICATION
    assert claim.event_date.start == date(2026, 10, 13)


def test_yesterday_is_the_day_before_publication():
    claim = only("Yesterday we closed our $40M Series B.")
    assert claim.event_date is not None and claim.event_date.start == date(2026, 10, 12)


def test_without_a_publication_date_today_dates_nothing():
    assert only("Today we announced our $40M Series B.", published=None).event_date is None


@pytest.mark.parametrize(
    ("text", "start", "precision"),
    [
        ("On March 3, 2026, we closed our $40M Series B.", date(2026, 3, 3), DatePrecision.DAY),
        (
            "We raised $40M in Series B funding in March 2026.",
            date(2026, 3, 1),
            DatePrecision.MONTH,
        ),
    ],
)
def test_explicit_dates_in_the_sentence(text, start, precision):
    claim = only(text)
    assert claim.event_date is not None
    assert (claim.event_date.start, claim.event_date.precision) == (start, precision)
    assert claim.event_date.basis is EventDateBasis.EXPLICIT_IN_TEXT


def test_an_impossible_date_is_no_date():
    assert only("On February 30, 2026, we closed our $40M Series B.").event_date is None


def test_no_date_language_means_no_event_date():
    """The publication date is never borrowed without a dating phrase."""
    assert only("We raised $40M in Series B funding.").event_date is None


# --- merging --------------------------------------------------------------------------------


def test_one_claim_across_blocks_keeps_up_to_two_excerpts():
    result = classify(
        [
            TextBlock(EvidenceKind.TITLE, "Acme raises $40M Series B"),
            TextBlock(EvidenceKind.SUMMARY, "We raised $40M in Series B funding."),
            TextBlock(EvidenceKind.BODY_TEXT, "Yes, we've closed our $40M Series B."),
        ],
        aliases=ACME,
        first_party=True,
        published_at=PUBLISHED,
    )
    (claim,) = result.claims
    assert [kind for kind, _, _ in claim.excerpts] == [EvidenceKind.TITLE, EvidenceKind.SUMMARY]
    assert claim.basis is ParticipantBasis.NAMED_SUBJECT  # the first match's basis stands


def test_long_sentences_are_excerpted_around_the_match():
    text = "In a year of change, " * 30 + "we raised $40M in Series B funding, " + "and more. " * 30
    claim = only(text.replace(". ", ", "))
    _, excerpt, _ = claim.excerpts[0]
    assert len(excerpt) <= 300 and "Series B" in excerpt


@pytest.mark.parametrize(
    "text", ["We raised $40M.", "We raised $40M, led by Example Ventures.", "Acme raises $40M"]
)
def test_an_amount_at_the_end_of_a_sentence_still_counts(text):
    claim = only(text, kind=EvidenceKind.TITLE)
    assert claim.claim_subject == "$40m"


# --- Stage 6 audit: misattributions found by adversarial review ------------------------


@pytest.mark.parametrize(
    "text",
    [
        # Charity, not financing.
        "This year we raised $1 million for local food banks.",
        "We raised $2 million to support local schools.",
        "We raised $1M in donations for flood relief.",
        # Reducing something other than headcount.
        "We reduced staff turnover by 30% last year.",
        "We've reduced our team's onboarding time to two days.",
        "We reduced our team size of meetings.",
        # Platforms and features, not places or products.
        "We have expanded to Windows and Linux.",
        "We launched Kubernetes support today.",
        "We released Slack integration for all plans.",
        # A customer testimonial hosted on the company's own site.
        "Since switching to Acme, we've launched Globex Pay in three weeks.",
        "With Acme, we raised our Series B faster, says Globex CFO Jane Doe.",
        "Thanks to Acme we raised $10M in seed funding.",
    ],
)
def test_first_person_text_that_is_not_the_company_event_is_refused(text):
    none(text)


@pytest.mark.parametrize(
    "text",
    [
        # Title case: "By" is not a company.
        "Acme Acquired By Globex",
        # A divestiture: a unit of Acme, not Acme.
        "Globex acquires Acme's analytics unit",
        # A longer name that merely starts with the alias.
        "Globex acquires Acme Health from its founders",
        # Costs, not staff.
        "Acme Cuts 10% Of Staff Costs",
        # Hearsay after the claim.
        "Acme raises $40M, sources say",
        "Acme to be acquired by Globex, report says",
        "Acme raises $5 million for charity",
    ],
)
def test_named_text_that_misattributes_is_refused(text):
    result = run(text, first_party=False)
    claims = [(c.signal_type, c.role, c.counterparty) for c in result.claims]
    if text == "Acme Acquired By Globex":
        # The one supported reading.
        assert claims == [(SignalType.ACQUISITION, ClaimRole.ACQUIRED, "Globex")]
    else:
        assert claims == [], (text, claims)


def test_a_title_is_never_taken_for_a_person():
    result = run("Acme Hires Former Globex CEO John Smith", first_party=False)
    assert [c.claim_subject for c in result.claims] in ([], ["John Smith"])


@pytest.mark.parametrize(
    ("text", "signal_type"),
    [
        ("Globex acquires Acme for $2 billion", SignalType.ACQUISITION),
        ("Globex acquires Acme.", SignalType.ACQUISITION),
        ("Acme raises $40M", SignalType.FUNDING),
        ("Acme cuts 10% of staff", SignalType.LAYOFF),
        ("Acme expands into Germany", SignalType.EXPANSION),
    ],
)
def test_the_tightened_named_rules_still_fire(text, signal_type):
    (claim,) = run(text, first_party=False).claims
    assert claim.signal_type is signal_type


@pytest.mark.parametrize(
    ("text", "signal_type"),
    [
        ("We raised $40M led by Sequoia.", SignalType.FUNDING),
        ("We reduced our workforce by 10%.", SignalType.LAYOFF),
        ("We made the difficult decision to reduce the size of our team.", SignalType.LAYOFF),
        ("We're expanding into Canada.", SignalType.EXPANSION),
        ("We launched Acme Pay today.", SignalType.PRODUCT_LAUNCH),
        ("At Acme, we've raised our Series B.", SignalType.FUNDING),
    ],
)
def test_the_tightened_first_person_rules_still_fire(text, signal_type):
    assert only(text).signal_type is signal_type


# --- Stage 6 live validation follow-ups -------------------------------------------------


def test_a_count_is_not_a_product_name():
    assert run("Acme Launches 100+ Capabilities for AI", first_party=False).claims == []


def test_a_bare_year_dates_the_event_to_that_year():
    claim = only("And in 2020, we introduced Acme Cloud Clusters.")
    assert claim.event_date is not None
    assert (claim.event_date.start, claim.event_date.precision, claim.event_date.basis) == (
        date(2020, 1, 1),
        DatePrecision.YEAR,
        EventDateBasis.EXPLICIT_IN_TEXT,
    )


@pytest.mark.parametrize(
    "text",
    [
        "Last year, we introduced Acme Score, our risk model.",
        "Two years ago we launched Acme Pay.",
        "Back in 2019, Acme raised $5M in seed funding.",
    ],
)
def test_a_retrospective_is_not_news(text):
    none(text)
    assert run(text, first_party=False).claims == []
