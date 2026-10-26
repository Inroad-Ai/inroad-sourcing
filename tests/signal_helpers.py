"""Builders shared by the company-signal tests. Every value is synthetic;
the defaults describe one valid first-party funding claim, and each test
overrides only what it is about."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime
from typing import Any

from app.domain.signals import (
    DatePrecision,
    EventDate,
    EventDateBasis,
    EvidenceExcerpt,
    EvidenceKind,
    IdentityAssessment,
    ParticipantBasis,
    PublishedAt,
    PublishedAtSource,
    PublisherRelation,
    SignalCandidate,
    SignalProvider,
    SignalType,
    SourceItem,
    SourceKind,
)

OBSERVED = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
DOMAIN = "acme.com"
COMPANY_SITE = "acme.com"


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


REVISION = sha("revision-1")
RECORD_REVISION = sha("gdelt-record-1")
POST_REVISION = sha("hn-post-1")


def published(day: date, source: PublishedAtSource = PublishedAtSource.JSON_LD_DATE_PUBLISHED):
    return PublishedAt(datetime(day.year, day.month, day.day, 9, 0, tzinfo=UTC), source)


def first_party_item(**overrides: Any) -> SourceItem:
    values: dict[str, Any] = {
        "provider": SignalProvider.FIRST_PARTY,
        "kind": SourceKind.WEB_PAGE,
        "url": "https://www.acme.com/news/series-b",
        "normalized_url": "https://acme.com/news/series-b",
        "publisher_host": "www.acme.com",
        "title": "Acme raises $40M Series B",
        "observed_at": OBSERVED,
        "revision_hash": REVISION,
        "published_at": published(date(2026, 10, 14)),
    }
    values.update(overrides)
    return SourceItem(**values)


def index_record(**overrides: Any) -> SourceItem:
    values: dict[str, Any] = {
        "provider": SignalProvider.GDELT,
        "kind": SourceKind.NEWS_INDEX_RECORD,
        "url": "https://news.example.org/2026/10/acme-series-b",
        "normalized_url": "https://news.example.org/2026/10/acme-series-b",
        "publisher_host": "news.example.org",
        "title": "Acme raises $40M to expand in Europe",
        "observed_at": OBSERVED,
        "revision_hash": RECORD_REVISION,
        "provider_seen_at": datetime(2026, 10, 15, 3, 0, tzinfo=UTC),
    }
    values.update(overrides)
    return SourceItem(**values)


def hn_post(**overrides: Any) -> SourceItem:
    values: dict[str, Any] = {
        "provider": SignalProvider.HN_HIRING,
        "kind": SourceKind.COMMUNITY_POST,
        "url": "https://news.ycombinator.com/item?id=2000",
        "normalized_url": "https://news.ycombinator.com/item?id=2000",
        "publisher_host": "news.ycombinator.com",
        "title": "Acme | Senior Backend Engineer | Remote (EU)",
        "observed_at": OBSERVED,
        "revision_hash": POST_REVISION,
    }
    values.update(overrides)
    return SourceItem(**values)


def first_party_identity(**overrides: Any) -> IdentityAssessment:
    values: dict[str, Any] = {
        "domain": DOMAIN,
        "publisher_relation": PublisherRelation.FIRST_PARTY,
        "participant_basis": ParticipantBasis.FIRST_PERSON_STATEMENT,
        "company_site": COMPANY_SITE,
    }
    values.update(overrides)
    return IdentityAssessment(**values)


def third_party_identity(**overrides: Any) -> IdentityAssessment:
    values: dict[str, Any] = {
        "domain": DOMAIN,
        "publisher_relation": PublisherRelation.THIRD_PARTY,
        "participant_basis": ParticipantBasis.NAMED_SUBJECT,
        "matched_alias": "Acme",
        "company_site": COMPANY_SITE,
    }
    values.update(overrides)
    return IdentityAssessment(**values)


def excerpt(**overrides: Any) -> EvidenceExcerpt:
    values: dict[str, Any] = {
        "text": "today we announced our $40M Series B",
        "kind": EvidenceKind.BODY_TEXT,
        "matched_rule": "funding.first_person.series",
        "revision_hash": REVISION,
    }
    values.update(overrides)
    return EvidenceExcerpt(**values)


def candidate(**overrides: Any) -> SignalCandidate:
    values: dict[str, Any] = {
        "domain": DOMAIN,
        "signal_type": SignalType.FUNDING,
        "identity": first_party_identity(),
        "source": first_party_item(),
        "title": "Acme raises $40M Series B",
        "evidence": (excerpt(),),
    }
    values.update(overrides)
    return SignalCandidate(**values)


def third_party_candidate(**overrides: Any) -> SignalCandidate:
    values: dict[str, Any] = {
        "identity": third_party_identity(),
        "source": index_record(),
        "title": "Acme raises $40M to expand in Europe",
        "evidence": (
            excerpt(
                text="Acme raises $40M",
                kind=EvidenceKind.PROVIDER_TITLE,
                matched_rule="funding.named_subject.raises",
                revision_hash=RECORD_REVISION,
            ),
        ),
    }
    values.update(overrides)
    return candidate(**values)


def hn_candidate(**overrides: Any) -> SignalCandidate:
    values: dict[str, Any] = {
        "signal_type": SignalType.HIRING_ANNOUNCEMENT,
        "identity": third_party_identity(),
        "source": hn_post(),
        "title": "Acme | Senior Backend Engineer | Remote (EU)",
        "evidence": (
            excerpt(
                text="Acme | Senior Backend Engineer | Remote (EU)",
                kind=EvidenceKind.BODY_TEXT,
                matched_rule="hn.hiring_thread.header",
                revision_hash=POST_REVISION,
            ),
        ),
    }
    values.update(overrides)
    return candidate(**values)


def day_event(day: date, basis: EventDateBasis = EventDateBasis.EXPLICIT_IN_TEXT) -> EventDate:
    return EventDate(start=day, precision=DatePrecision.DAY, basis=basis, evidence=f"on {day}")
