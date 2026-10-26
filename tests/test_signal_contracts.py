"""Contract invariants for company signals (app/domain/signals.py): identity,
claim provenance, evidence, dates and deduplication keys. Pure - no network,
no database."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from app.domain.signals import (
    MAX_EXCERPT_CHARS,
    MAX_TITLE_CHARS,
    MAX_URL_CHARS,
    ClaimRole,
    ClaimSource,
    DatePrecision,
    EventDate,
    EventDateBasis,
    EvidenceCheck,
    EvidenceKind,
    IndependentVerification,
    InvalidSignalError,
    ParticipantBasis,
    PublisherRelation,
    SignalFailureCode,
    SignalInvariant,
    SignalProvider,
    SignalType,
    SourceKind,
    failure_code_for_fetch,
    failure_code_for_status,
    is_source_gone_status,
    make_claim_key,
    plausible_published_at,
    site_key,
    source_key_for_url,
)
from app.domain.website_discovery import DiscoveryFailureReason
from tests.signal_helpers import (
    OBSERVED,
    REVISION,
    candidate,
    day_event,
    excerpt,
    first_party_identity,
    first_party_item,
    hn_candidate,
    hn_post,
    index_record,
    published,
    sha,
    third_party_candidate,
    third_party_identity,
)


def _raises(code: SignalInvariant):
    return pytest.raises(InvalidSignalError, match=f"^{code.value}:")


# --- valid shapes and derived provenance -------------------------------------


def test_first_party_claim_is_a_company_statement_checked_against_fetched_content():
    signal = candidate()
    assert signal.claim_source is ClaimSource.COMPANY_STATEMENT
    assert signal.evidence_check is EvidenceCheck.EXCERPT_IN_FETCHED_PAGE
    assert signal.independent_verification is IndependentVerification.UNVERIFIED


def test_a_hiring_post_is_self_posted_and_checked_against_the_post():
    signal = hn_candidate()
    assert signal.claim_source is ClaimSource.SELF_POSTED_THIRD_PARTY_SITE
    assert signal.evidence_check is EvidenceCheck.EXCERPT_IN_FETCHED_POST
    assert signal.independent_verification is IndependentVerification.UNVERIFIED
    assert signal.source.is_fetched


def test_a_hiring_post_is_only_ever_a_community_post_quoted_as_body_text():
    with _raises(SignalInvariant.SOURCE_KIND_NOT_ALLOWED):
        hn_post(kind=SourceKind.WEB_PAGE)
    with _raises(SignalInvariant.EVIDENCE_KIND_MISMATCH):
        hn_candidate(
            evidence=(excerpt(kind=EvidenceKind.TITLE, revision_hash=hn_post().revision_hash),)
        )


def test_a_hiring_post_is_never_first_party():
    with _raises(SignalInvariant.PUBLISHER_RELATION_MISMATCH):
        hn_candidate(identity=first_party_identity())


def test_third_party_index_claim_is_a_report_with_metadata_only_evidence():
    signal = third_party_candidate()
    assert signal.claim_source is ClaimSource.THIRD_PARTY_REPORT
    assert signal.evidence_check is EvidenceCheck.PROVIDER_METADATA_ONLY
    assert signal.independent_verification is IndependentVerification.UNVERIFIED


def test_independent_verification_has_no_value_other_than_unverified():
    assert list(IndependentVerification) == [IndependentVerification.UNVERIFIED]


def test_any_other_verification_value_is_rejected():
    with _raises(SignalInvariant.VERIFICATION_NOT_SUPPORTED):
        candidate(independent_verification="corroborated")


# --- identity: publisher, mentioned entity, participant ----------------------


def test_mention_only_item_cannot_become_a_signal():
    identity = third_party_identity(participant_basis=ParticipantBasis.NOT_ESTABLISHED)
    assert identity.establishes_participant is False
    with _raises(SignalInvariant.PARTICIPANT_NOT_ESTABLISHED):
        third_party_candidate(identity=identity)


def test_publishing_on_own_site_is_not_participation():
    identity = first_party_identity(participant_basis=ParticipantBasis.NOT_ESTABLISHED)
    with _raises(SignalInvariant.PARTICIPANT_NOT_ESTABLISHED):
        candidate(identity=identity)


def test_first_person_statement_requires_first_party_publisher():
    with _raises(SignalInvariant.FIRST_PERSON_REQUIRES_FIRST_PARTY):
        third_party_identity(participant_basis=ParticipantBasis.FIRST_PERSON_STATEMENT)


@pytest.mark.parametrize("alias", [None, "", "   "])
def test_named_subject_requires_the_matched_alias(alias):
    with _raises(SignalInvariant.NAMED_SUBJECT_REQUIRES_ALIAS):
        third_party_identity(matched_alias=alias)


def test_first_party_requires_the_resolved_company_site():
    with _raises(SignalInvariant.FIRST_PARTY_REQUIRES_COMPANY_SITE):
        first_party_identity(company_site=None)


def test_identity_for_another_domain_is_rejected():
    with _raises(SignalInvariant.DOMAIN_MISMATCH):
        candidate(identity=first_party_identity(domain="other.com"))


def test_first_party_provider_cannot_produce_a_third_party_claim():
    with _raises(SignalInvariant.PUBLISHER_RELATION_MISMATCH):
        candidate(identity=third_party_identity())


def test_index_provider_cannot_produce_a_first_party_claim():
    with _raises(SignalInvariant.PUBLISHER_RELATION_MISMATCH):
        third_party_candidate(identity=first_party_identity())


def test_first_party_item_must_be_on_the_company_site():
    item = first_party_item(publisher_host="blog.partner.io")
    with _raises(SignalInvariant.PUBLISHER_RELATION_MISMATCH):
        candidate(source=item)


def test_third_party_item_on_the_company_site_is_inconsistent():
    record = index_record(publisher_host="www.acme.com")
    with _raises(SignalInvariant.PUBLISHER_RELATION_MISMATCH):
        third_party_candidate(source=record)


def test_www_host_counts_as_the_company_site():
    assert candidate(source=first_party_item(publisher_host="WWW.Acme.com.")).domain == "acme.com"


# --- roles ---------------------------------------------------------------------


@pytest.mark.parametrize("signal_type", [SignalType.ACQUISITION, SignalType.LEADERSHIP_CHANGE])
def test_two_sided_types_require_a_role(signal_type):
    with _raises(SignalInvariant.ROLE_REQUIRED):
        candidate(signal_type=signal_type)


def test_role_must_belong_to_the_type():
    with _raises(SignalInvariant.ROLE_REQUIRED):
        candidate(signal_type=SignalType.ACQUISITION, claim_role=ClaimRole.JOINED)


def test_single_sided_types_carry_no_role():
    with _raises(SignalInvariant.ROLE_NOT_ALLOWED):
        candidate(signal_type=SignalType.FUNDING, claim_role=ClaimRole.ACQUIRER)


def test_acquired_company_is_a_valid_role():
    signal = candidate(
        signal_type=SignalType.ACQUISITION, claim_role=ClaimRole.ACQUIRED, counterparty="Globex"
    )
    assert signal.claim_role is ClaimRole.ACQUIRED


# --- evidence ------------------------------------------------------------------


def test_signal_without_evidence_is_rejected():
    with _raises(SignalInvariant.MISSING_EVIDENCE):
        candidate(evidence=())


def test_at_most_two_excerpts():
    many = tuple(excerpt(text=f"excerpt {i}") for i in range(3))
    with _raises(SignalInvariant.TOO_MUCH_EVIDENCE):
        candidate(evidence=many)


def test_duplicate_excerpts_are_rejected():
    with _raises(SignalInvariant.DUPLICATE_EVIDENCE):
        candidate(evidence=(excerpt(), excerpt()))


def test_evidence_must_come_from_the_observed_revision():
    with _raises(SignalInvariant.EVIDENCE_REVISION_MISMATCH):
        candidate(evidence=(excerpt(revision_hash=sha("an older revision")),))


def test_fetched_content_cannot_carry_provider_title_evidence():
    with _raises(SignalInvariant.EVIDENCE_KIND_MISMATCH):
        candidate(evidence=(excerpt(kind=EvidenceKind.PROVIDER_TITLE),))


def test_index_record_cannot_claim_body_text_evidence():
    record = index_record()
    with _raises(SignalInvariant.EVIDENCE_KIND_MISMATCH):
        third_party_candidate(
            evidence=(excerpt(kind=EvidenceKind.BODY_TEXT, revision_hash=record.revision_hash),)
        )


def test_excerpt_length_is_bounded():
    assert excerpt(text="x" * MAX_EXCERPT_CHARS)
    with _raises(SignalInvariant.TEXT_TOO_LONG):
        excerpt(text="x" * (MAX_EXCERPT_CHARS + 1))


@pytest.mark.parametrize("text", ["", "   "])
def test_excerpt_cannot_be_empty(text):
    with _raises(SignalInvariant.EMPTY_TEXT):
        excerpt(text=text)


# --- text limits -----------------------------------------------------------------


def test_title_length_is_bounded():
    with _raises(SignalInvariant.TEXT_TOO_LONG):
        candidate(title="x" * (MAX_TITLE_CHARS + 1))


def test_description_and_counterparty_are_optional_but_bounded():
    assert candidate(description=None, counterparty=None)
    with _raises(SignalInvariant.TEXT_TOO_LONG):
        candidate(description="x" * 1001)
    with _raises(SignalInvariant.EMPTY_TEXT):
        candidate(description="  ")


def test_url_length_is_bounded():
    with _raises(SignalInvariant.TEXT_TOO_LONG):
        first_party_item(url="https://acme.com/" + "a" * MAX_URL_CHARS)


# --- source items ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "kind"),
    [
        (SignalProvider.FIRST_PARTY, SourceKind.NEWS_INDEX_RECORD),
        (SignalProvider.GDELT, SourceKind.WEB_PAGE),
        (SignalProvider.GDELT, SourceKind.FEED_ITEM),
    ],
)
def test_provider_produces_only_its_own_source_kinds(provider, kind):
    with _raises(SignalInvariant.SOURCE_KIND_NOT_ALLOWED):
        first_party_item(provider=provider, kind=kind)


def test_provider_seen_time_belongs_to_index_records_only():
    with _raises(SignalInvariant.PROVIDER_SEEN_NOT_ALLOWED):
        first_party_item(provider_seen_at=OBSERVED)


def test_observed_at_must_be_timezone_aware():
    with _raises(SignalInvariant.NAIVE_DATETIME):
        first_party_item(observed_at=datetime(2026, 10, 20, 12, 0))


@pytest.mark.parametrize("bad", ["", "abc", "A" * 64, REVISION[:-1]])
def test_revision_hash_must_be_sha256_hex(bad):
    with _raises(SignalInvariant.INVALID_REVISION_HASH):
        first_party_item(revision_hash=bad)


def test_index_record_is_not_fetched_content():
    assert first_party_item().is_fetched is True
    assert first_party_item(kind=SourceKind.FEED_ITEM).is_fetched is True
    assert index_record().is_fetched is False


# --- dates ---------------------------------------------------------------------------


def test_month_precision_starts_on_the_first():
    with _raises(SignalInvariant.INVALID_EVENT_DATE):
        EventDate(date(2026, 3, 2), DatePrecision.MONTH, EventDateBasis.EXPLICIT_IN_TEXT, "March")


def test_year_precision_starts_on_january_first():
    with _raises(SignalInvariant.INVALID_EVENT_DATE):
        EventDate(date(2026, 2, 1), DatePrecision.YEAR, EventDateBasis.EXPLICIT_IN_TEXT, "2026")


def test_relative_event_date_has_day_precision():
    with _raises(SignalInvariant.INVALID_EVENT_DATE):
        EventDate(
            date(2026, 3, 1), DatePrecision.MONTH, EventDateBasis.RELATIVE_TO_PUBLICATION, "today"
        )


def test_event_date_is_a_date_not_a_datetime():
    with _raises(SignalInvariant.INVALID_EVENT_DATE):
        EventDate(
            datetime(2026, 3, 1, tzinfo=UTC),
            DatePrecision.DAY,
            EventDateBasis.EXPLICIT_IN_TEXT,
            "March 1",
        )


def test_event_date_needs_its_dating_phrase():
    with _raises(SignalInvariant.EMPTY_TEXT):
        EventDate(date(2026, 3, 1), DatePrecision.DAY, EventDateBasis.EXPLICIT_IN_TEXT, " ")


@pytest.mark.parametrize(
    ("start", "precision", "end"),
    [
        (date(2026, 3, 4), DatePrecision.DAY, date(2026, 3, 4)),
        (date(2026, 12, 1), DatePrecision.MONTH, date(2026, 12, 31)),
        (date(2028, 2, 1), DatePrecision.MONTH, date(2028, 2, 29)),
        (date(2026, 1, 1), DatePrecision.YEAR, date(2026, 12, 31)),
    ],
)
def test_event_date_end_covers_the_whole_period(start, precision, end):
    assert EventDate(start, precision, EventDateBasis.EXPLICIT_IN_TEXT, "x").end == end


def test_relative_event_date_needs_a_real_publication_date():
    with _raises(SignalInvariant.EVENT_DATE_NEEDS_PUBLICATION):
        candidate(
            source=first_party_item(published_at=None),
            event_date=day_event(date(2026, 10, 14), EventDateBasis.RELATIVE_TO_PUBLICATION),
        )


@pytest.mark.parametrize("lag_days", [0, 1, 2])
def test_relative_event_date_may_trail_publication_slightly(lag_days):
    publication = date(2026, 10, 14)
    signal = candidate(
        source=first_party_item(published_at=published(publication)),
        event_date=day_event(
            publication - timedelta(days=lag_days), EventDateBasis.RELATIVE_TO_PUBLICATION
        ),
    )
    assert signal.event_date is not None


@pytest.mark.parametrize("offset_days", [-3, 1])
def test_relative_event_date_far_from_publication_is_rejected(offset_days):
    publication = date(2026, 10, 14)
    with _raises(SignalInvariant.INVALID_EVENT_DATE):
        candidate(
            source=first_party_item(published_at=published(publication)),
            event_date=day_event(
                publication + timedelta(days=offset_days), EventDateBasis.RELATIVE_TO_PUBLICATION
            ),
        )


def test_explicit_event_date_does_not_depend_on_publication():
    signal = candidate(
        source=first_party_item(published_at=None), event_date=day_event(date(2026, 9, 30))
    )
    assert signal.event_date is not None


def test_index_record_keeps_seen_time_apart_from_publication():
    record = index_record()
    assert record.published_at is None
    assert record.provider_seen_at is not None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (datetime(1970, 1, 1, tzinfo=UTC), False),  # CMS default
        (datetime(1994, 12, 31, tzinfo=UTC), False),
        (datetime(2026, 10, 14, tzinfo=UTC), True),
        (OBSERVED + timedelta(hours=23), True),  # within skew
        (OBSERVED + timedelta(days=2), False),
    ],
)
def test_plausible_published_at(value, expected):
    result = plausible_published_at(value, observed_at=OBSERVED, max_future_skew=timedelta(days=1))
    assert result is expected


def test_plausible_published_at_rejects_naive_datetimes():
    with _raises(SignalInvariant.NAIVE_DATETIME):
        plausible_published_at(
            datetime(2026, 1, 1), observed_at=OBSERVED, max_future_skew=timedelta(days=1)
        )


# --- deduplication keys ---------------------------------------------------------------


def test_feed_item_and_its_article_page_are_one_source_item():
    feed = first_party_item(kind=SourceKind.FEED_ITEM)
    page = first_party_item(kind=SourceKind.WEB_PAGE, url="https://acme.com/news/series-b?utm=x")
    assert feed.source_key == page.source_key


def test_source_key_is_fixed_size_and_url_specific():
    key = source_key_for_url("https://acme.com/a")
    assert len(key) == 64
    assert key != source_key_for_url("https://acme.com/b")


def test_source_key_needs_a_url():
    with _raises(SignalInvariant.EMPTY_TEXT):
        source_key_for_url("")


def test_claim_key_ignores_case_and_whitespace():
    assert make_claim_key(SignalType.LEADERSHIP_CHANGE, ClaimRole.JOINED, "Jane  Doe") == (
        make_claim_key(SignalType.LEADERSHIP_CHANGE, ClaimRole.JOINED, " jane doe ")
    )


def test_two_claims_in_one_article_have_different_identities():
    cto = candidate(
        signal_type=SignalType.LEADERSHIP_CHANGE, claim_role=ClaimRole.JOINED, claim_subject="Jane"
    )
    cfo = candidate(
        signal_type=SignalType.LEADERSHIP_CHANGE, claim_role=ClaimRole.DEPARTED, claim_subject="Bo"
    )
    assert cto.source.source_key == cfo.source.source_key
    assert cto.identity_key != cfo.identity_key


def test_same_event_from_two_sources_is_two_signals():
    """Cross-source event merging is deliberately not done."""
    assert candidate().identity_key != third_party_candidate().identity_key


def test_identity_key_is_stable_across_re_reads():
    assert candidate().identity_key == candidate(source=first_party_item()).identity_key


# --- failure codes ---------------------------------------------------------------------


@pytest.mark.parametrize("reason", list(DiscoveryFailureReason))
def test_every_fetch_failure_maps_to_a_signal_code(reason):
    assert isinstance(failure_code_for_fetch(reason), SignalFailureCode)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (404, SignalFailureCode.NOT_FOUND),
        (410, SignalFailureCode.NOT_FOUND),
        (429, SignalFailureCode.RATE_LIMITED),
        (500, SignalFailureCode.PROVIDER_UNAVAILABLE),
        (503, SignalFailureCode.PROVIDER_UNAVAILABLE),
        (403, SignalFailureCode.UNEXPECTED_STATUS),
        (301, SignalFailureCode.UNEXPECTED_STATUS),
    ],
)
def test_status_codes_map_deterministically(status, code):
    assert failure_code_for_status(status) is code


@pytest.mark.parametrize(("status", "gone"), [(404, True), (410, True), (500, False), (429, False)])
def test_only_404_and_410_count_as_gone(status, gone):
    assert is_source_gone_status(status) is gone


@pytest.mark.parametrize(
    ("host", "key"),
    [("www.acme.com", "acme.com"), ("ACME.com.", "acme.com"), ("blog.acme.com", "blog.acme.com")],
)
def test_site_key(host, key):
    assert site_key(host) == key


def test_publisher_relation_and_claim_source_are_distinct_vocabularies():
    assert {r.value for r in PublisherRelation} == {"first_party", "third_party"}
    assert {c.value for c in ClaimSource} == {
        "company_statement",
        "third_party_report",
        "self_posted_third_party_site",
    }


# --- evidence provenance per source kind ------------------------------------------------


def test_feed_entry_evidence_is_labelled_as_checked_against_the_feed():
    entry = first_party_item(kind=SourceKind.FEED_ITEM)
    signal = candidate(source=entry, evidence=(excerpt(kind=EvidenceKind.SUMMARY),))
    assert signal.evidence_check is EvidenceCheck.EXCERPT_IN_FETCHED_FEED


def test_a_feed_entry_has_no_article_body_to_quote():
    entry = first_party_item(kind=SourceKind.FEED_ITEM)
    with _raises(SignalInvariant.EVIDENCE_KIND_MISMATCH):
        candidate(source=entry, evidence=(excerpt(kind=EvidenceKind.BODY_TEXT),))


def test_every_source_kind_has_exactly_one_evidence_check():
    checks = {
        kind: candidate(
            source=first_party_item(kind=kind),
            evidence=(excerpt(kind=EvidenceKind.TITLE),),
        ).evidence_check
        for kind in (SourceKind.WEB_PAGE, SourceKind.FEED_ITEM)
    }
    assert checks == {
        SourceKind.WEB_PAGE: EvidenceCheck.EXCERPT_IN_FETCHED_PAGE,
        SourceKind.FEED_ITEM: EvidenceCheck.EXCERPT_IN_FETCHED_FEED,
    }
    assert third_party_candidate().evidence_check is EvidenceCheck.PROVIDER_METADATA_ONLY
