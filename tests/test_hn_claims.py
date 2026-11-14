"""What a Hacker News post becomes in the signal model
(app/signals/hn_claims.py). Pure; every post is synthetic."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime

import pytest

from app.domain.signal_identity import (
    ProofKind,
    ProofStep,
    Resolution,
    ResolutionMethod,
    ResolutionStatus,
)
from app.domain.signals import (
    ClaimSource,
    DatePrecision,
    EventDateBasis,
    EvidenceCheck,
    EvidenceKind,
    InvalidSignalError,
    ParticipantBasis,
    PublishedAtSource,
    PublisherRelation,
    SignalProvider,
    SignalType,
    SourceKind,
)
from app.signals.hn import HnPost, parse_item, parse_post
from app.signals.hn_claims import (
    HIRING_CLAIM_VERSION,
    HIRING_POST_RULE,
    THREAD_POST,
    hiring_claim,
    mention_of,
    post_url,
    source_of,
    thread_event_date,
)
from tests.hn_helpers import hn_thread

THREAD_ID = 1000
POSTED = 1790000000
OBSERVED = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
HEADER = "Acme | Senior Backend Engineer | Remote (EU)"
SEPTEMBER = "Ask HN: Who is hiring? (September 2026)"  # POSTED is 2026-09-21
THREAD = hn_thread(THREAD_ID, SEPTEMBER)


def post(text: str = f"{HEADER}<p>We build robots.", **fields) -> HnPost:
    payload = {
        "id": 2000,
        "type": "comment",
        "parent": THREAD_ID,
        "time": POSTED,
        "text": text,
        **fields,
    }
    item = parse_item(json.dumps(payload).encode())
    assert item is not None
    parsed = parse_post(item, thread_id=THREAD_ID)
    assert parsed is not None
    return parsed


def decision(status: ResolutionStatus = ResolutionStatus.RESOLVED, **overrides) -> Resolution:
    values = {
        "status": status,
        "method": ResolutionMethod.ITEM_LINK_SITE_NAME,
        "decided_at": OBSERVED,
        "resolver_version": "site-name-v1",
        "domain": "acme.com",
        "proof": (ProofStep(ProofKind.SITE_NAME, "Acme"),),
    }
    values.update(overrides)
    return Resolution(**values)


def test_a_post_is_a_community_post_dated_by_the_api():
    source = source_of(post(), observed_at=OBSERVED)
    assert source is not None
    assert (source.provider, source.kind) == (SignalProvider.HN_HIRING, SourceKind.COMMUNITY_POST)
    assert source.url == source.normalized_url == post_url(2000)
    assert source.url == "https://news.ycombinator.com/item?id=2000"
    assert source.publisher_host == "news.ycombinator.com"
    assert source.title == HEADER
    assert source.observed_at == OBSERVED
    assert source.published_at is not None
    assert source.published_at.value == datetime.fromtimestamp(POSTED, tz=UTC)
    assert source.published_at.source is PublishedAtSource.PROVIDER_ITEM_TIME
    assert source.is_fetched


def test_an_edit_is_a_new_revision():
    text = f"{HEADER}<p>We build robots."
    first = post(text)
    edited = post(f"{HEADER}<p>We build better robots.")
    assert first.revision_hash == hashlib.sha256(text.encode()).hexdigest()
    assert first.revision_hash != edited.revision_hash


def test_a_post_with_an_empty_first_line_is_not_a_source():
    assert source_of(post("<p>Acme is hiring."), observed_at=OBSERVED) is None


def test_a_parsed_post_mentions_its_company_with_every_link():
    mention = mention_of(
        post(
            'Acme | Engineer<p><a href="https://acme.com/">site</a> '
            '<a href="https://jobs.lever.co/acme-robotics/1">apply</a>'
        )
    )
    assert mention is not None
    assert mention.name == "Acme"
    assert [(link.url, link.board_provider, link.board_token) for link in mention.links] == [
        ("https://acme.com/", None, None),
        ("https://jobs.lever.co/acme-robotics/1", "lever", "acme-robotics"),
    ]


@pytest.mark.parametrize("text", ["Rust developer at Acme", "Lead SWE | Toronto"])
def test_a_post_without_a_company_mentions_nothing(text):
    assert mention_of(post(text)) is None


def test_a_resolved_post_claims_its_company_is_hiring():
    the_post = post()
    source = source_of(the_post, observed_at=OBSERVED)
    assert source is not None
    claim = hiring_claim(
        the_post, thread_event_date(the_post, THREAD), THREAD_POST, source, decision()
    )

    assert (claim.domain, claim.signal_type) == ("acme.com", SignalType.HIRING_ANNOUNCEMENT)
    assert claim.identity.publisher_relation is PublisherRelation.THIRD_PARTY
    assert claim.identity.participant_basis is ParticipantBasis.NAMED_SUBJECT
    assert (claim.identity.matched_alias, claim.identity.company_site) == ("Acme", "acme.com")
    assert claim.claim_source is ClaimSource.SELF_POSTED_THIRD_PARTY_SITE
    assert claim.evidence_check is EvidenceCheck.EXCERPT_IN_FETCHED_POST
    (evidence,) = claim.evidence
    assert (evidence.text, evidence.kind, evidence.matched_rule) == (
        HEADER,
        EvidenceKind.BODY_TEXT,
        HIRING_POST_RULE,
    )
    assert evidence.revision_hash == source.revision_hash
    assert claim.event_date is not None
    assert (claim.event_date.start, claim.event_date.precision) == (
        date(2026, 9, 1),
        DatePrecision.MONTH,
    )
    assert claim.event_date.basis is EventDateBasis.THREAD_MONTH
    assert claim.event_date.evidence == SEPTEMBER
    assert claim.classifier_version == HIRING_CLAIM_VERSION


@pytest.mark.parametrize(
    "unresolved",
    [
        decision(ResolutionStatus.REJECTED),
        decision(ResolutionStatus.AMBIGUOUS),
        decision(ResolutionStatus.REJECTED, domain=None, proof=()),
    ],
)
def test_only_a_resolved_domain_becomes_a_claim(unresolved):
    the_post = post()
    source = source_of(the_post, observed_at=OBSERVED)
    assert source is not None
    with pytest.raises(ValueError):
        hiring_claim(the_post, thread_event_date(the_post, THREAD), THREAD_POST, source, unresolved)


def test_a_claim_is_dated_only_by_its_own_thread():
    the_post = post()
    source = source_of(the_post, observed_at=OBSERVED)
    assert source is not None
    with pytest.raises(ValueError):
        thread_event_date(the_post, hn_thread(THREAD_ID + 1, SEPTEMBER))


def test_a_post_cannot_predate_its_threads_month():
    the_post = post()  # posted 2026-09-21
    source = source_of(the_post, observed_at=OBSERVED)
    assert source is not None
    october = hn_thread(THREAD_ID, "Ask HN: Who is hiring? (October 2026)")
    with pytest.raises(InvalidSignalError, match="^invalid_event_date:"):
        hiring_claim(
            the_post, thread_event_date(the_post, october), THREAD_POST, source, decision()
        )
