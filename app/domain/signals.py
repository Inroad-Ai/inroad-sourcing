"""Pure domain types for company-signal collection (PR #7). No SQLAlchemy,
no httpx, no Pydantic, no Redis - same contract as app/domain/job_board.py.
docs/signals/DESIGN.md is the full design; this module holds the rules a
signal must satisfy before anything may persist it.

- A signal is one *claim* made by one *source item*:
  (domain, signal_type, source_key, claim_key). Two articles about the
  same event are two signals - cross-source event merging is deliberately
  not done here (DESIGN.md section 7).
- Publishing an item or being mentioned in it does not make a company the
  event's participant. IdentityAssessment says how participation was
  established, and a candidate without it cannot be constructed.
- Who makes the claim (claim_source), whether its evidence was checked
  against content this service fetched (evidence_check), and independent
  verification are three separate facts. Nothing in this schema version is
  independently verified: any other value is rejected.
- event_date, published_at, provider_seen_at and observed_at are separate.
  An EventDate exists only with the phrase from the source that dates the
  event; a publication or provider-seen date is never copied into it.

Invariant violations raise InvalidSignalError with a closed code rather
than being "fixed up": a candidate that breaks one is a classifier or
provider bug, and should be dropped and counted, not persisted."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum

from app.domain.extraction import normalize_identity_text
from app.domain.website_discovery import DiscoveryFailureReason

SIGNALS_SCHEMA_VERSION = 1
# Bumped whenever the deterministic classification rules change, so a
# stored signal always says which rule set produced it.
# v2 (Stage 6): attribution, hearsay, charity, feature and title-case fixes.
SIGNAL_CLASSIFIER_VERSION = "v2"

# Persisted-text limits. Schema-level, not tunable policy: the Stage 2
# migration CHECKs the same numbers.
MAX_URL_CHARS = 2048  # same bound as app/db/job_ingest.py
MAX_TITLE_CHARS = 300
MAX_DESCRIPTION_CHARS = 1000
MAX_COUNTERPARTY_CHARS = 200
MAX_CLAIM_SUBJECT_CHARS = 200
MAX_EXCERPT_CHARS = 300
MAX_EXCERPTS_PER_SIGNAL = 2
MAX_MATCHED_RULE_CHARS = 100

# A published date before this is almost always a CMS default (epoch, or a
# template's placeholder), not a real publication date.
MIN_PLAUSIBLE_PUBLISHED_AT = datetime(1995, 1, 1, tzinfo=UTC)
# "today announced" on an item published just after midnight UTC can refer
# to the previous local day; "yesterday" one further back.
MAX_RELATIVE_EVENT_LAG = timedelta(days=2)

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


# --- taxonomy ----------------------------------------------------------------


class SignalType(StrEnum):
    FUNDING = "funding"
    ACQUISITION = "acquisition"
    LEADERSHIP_CHANGE = "leadership_change"
    # An explicit statement of hiring plans. Never inferred from a job board
    # existing, a job count, or a careers page.
    HIRING_ANNOUNCEMENT = "hiring_announcement"
    EXPANSION = "expansion"
    PARTNERSHIP = "partnership"
    PRODUCT_LAUNCH = "product_launch"
    LAYOFF = "layoff"


class ClaimRole(StrEnum):
    """The company's side of a two-sided event."""

    ACQUIRER = "acquirer"
    ACQUIRED = "acquired"
    JOINED = "joined"
    DEPARTED = "departed"


# Types listed here require exactly one of these roles; every other type
# must carry no role.
ROLES_BY_TYPE: dict[SignalType, frozenset[ClaimRole]] = {
    SignalType.ACQUISITION: frozenset({ClaimRole.ACQUIRER, ClaimRole.ACQUIRED}),
    SignalType.LEADERSHIP_CHANGE: frozenset({ClaimRole.JOINED, ClaimRole.DEPARTED}),
}


# --- providers and sources ---------------------------------------------------


class SignalProvider(StrEnum):
    FIRST_PARTY = "first_party"  # the company's own news/press/blog pages and feeds
    GDELT = "gdelt"  # experimental; disabled until validated
    # Hacker News "Who is hiring?" posts (DESIGN.md section 19). Read from a
    # feed for every company at once, never by a company's signal run.
    HN_HIRING = "hn_hiring"


EXPERIMENTAL_PROVIDERS: frozenset[SignalProvider] = frozenset({SignalProvider.GDELT})
# Collected by a signal run for one company (SignalCollectionPolicy).
COMPANY_RUN_PROVIDERS: frozenset[SignalProvider] = frozenset(
    {SignalProvider.FIRST_PARTY, SignalProvider.GDELT}
)


class SourceKind(StrEnum):
    FEED_ITEM = "feed_item"  # an RSS/Atom entry
    WEB_PAGE = "web_page"  # an article or newsroom page we fetched
    NEWS_INDEX_RECORD = "news_index_record"  # a third-party index's record; article not fetched
    # A post on a community site the company does not own, read whole from
    # that site's official API.
    COMMUNITY_POST = "community_post"


PROVIDER_SOURCE_KINDS: dict[SignalProvider, frozenset[SourceKind]] = {
    SignalProvider.FIRST_PARTY: frozenset({SourceKind.FEED_ITEM, SourceKind.WEB_PAGE}),
    SignalProvider.GDELT: frozenset({SourceKind.NEWS_INDEX_RECORD}),
    SignalProvider.HN_HIRING: frozenset({SourceKind.COMMUNITY_POST}),
}

# Kinds whose content this service fetched itself, so evidence can be
# checked against it. Everything else is a provider's metadata about
# content we never fetched.
FETCHED_SOURCE_KINDS: frozenset[SourceKind] = frozenset(
    {SourceKind.FEED_ITEM, SourceKind.WEB_PAGE, SourceKind.COMMUNITY_POST}
)


class PublishedAtSource(StrEnum):
    """Where a publication date came from. A third-party index's "seen"
    date is deliberately not one of these - see SourceItem.provider_seen_at.
    `dateModified` is never a publication date either."""

    JSON_LD_DATE_PUBLISHED = "json_ld_date_published"
    META_ARTICLE_PUBLISHED_TIME = "meta_article_published_time"
    FEED_PUBLISHED = "feed_published"
    TIME_ELEMENT = "time_element"
    # The time the source's own API gives as when the item was posted (a
    # community post's submission time), not a time anyone else observed.
    PROVIDER_ITEM_TIME = "provider_item_time"


# --- claim provenance --------------------------------------------------------


class PublisherRelation(StrEnum):
    FIRST_PARTY = "first_party"  # published on the company's own site
    THIRD_PARTY = "third_party"


class ParticipantBasis(StrEnum):
    """How the company was established as a party to the event. Being the
    publisher, or being mentioned, is NOT_ESTABLISHED."""

    # The first-party publisher speaks as the participant ("we raised").
    FIRST_PERSON_STATEMENT = "first_person_statement"
    # A company alias is the subject (or, for ACQUIRED, the object) of the
    # matched event phrase ("Acme raises", "Globex acquires Acme").
    NAMED_SUBJECT = "named_subject"
    NOT_ESTABLISHED = "not_established"


class ClaimSource(StrEnum):
    """Who makes the claim. No value means the claim is true."""

    COMPANY_STATEMENT = "company_statement"
    THIRD_PARTY_REPORT = "third_party_report"
    # Someone presenting themselves as the company posted it on a site the
    # company does not own. Not the company's own site, not a reporter.
    SELF_POSTED_THIRD_PARTY_SITE = "self_posted_third_party_site"


# Who makes the claim in an item that is not on the company's own site.
THIRD_PARTY_CLAIM_SOURCES: dict[SignalProvider, ClaimSource] = {
    SignalProvider.GDELT: ClaimSource.THIRD_PARTY_REPORT,
    SignalProvider.HN_HIRING: ClaimSource.SELF_POSTED_THIRD_PARTY_SITE,
}


class EvidenceCheck(StrEnum):
    """Exactly what the evidence was checked against. A feed entry is the
    feed's summary of an article, not the article: an excerpt found there
    says nothing about what the article itself states."""

    # Located in an article/news page this service fetched.
    EXCERPT_IN_FETCHED_PAGE = "excerpt_in_fetched_page"
    # Located in a feed entry (title/summary) this service fetched; the
    # article it links to was not checked.
    EXCERPT_IN_FETCHED_FEED = "excerpt_in_fetched_feed"
    # A third-party index's own record (its headline); the article was never
    # fetched, so nothing about it was checked.
    PROVIDER_METADATA_ONLY = "provider_metadata_only"
    # Located in a community post this service read whole from the site's API.
    EXCERPT_IN_FETCHED_POST = "excerpt_in_fetched_post"


class IndependentVerification(StrEnum):
    """Whether anyone other than the claimant confirmed the claim. Only
    UNVERIFIED exists in this schema version: corroboration and primary
    records (e.g. a regulatory filing) are future work, and adding a value
    here must be a deliberate change, never a default."""

    UNVERIFIED = "unverified"


class EvidenceKind(StrEnum):
    TITLE = "title"
    SUMMARY = "summary"  # feed summary or meta description
    BODY_TEXT = "body_text"
    PROVIDER_TITLE = "provider_title"  # a third-party index's headline


# What each kind of source can actually contain. A feed entry has a title
# and a summary, never an article body; an index record has only the
# provider's headline.
EVIDENCE_KINDS_BY_SOURCE: dict[SourceKind, frozenset[EvidenceKind]] = {
    SourceKind.WEB_PAGE: frozenset(
        {EvidenceKind.TITLE, EvidenceKind.SUMMARY, EvidenceKind.BODY_TEXT}
    ),
    SourceKind.FEED_ITEM: frozenset({EvidenceKind.TITLE, EvidenceKind.SUMMARY}),
    SourceKind.NEWS_INDEX_RECORD: frozenset({EvidenceKind.PROVIDER_TITLE}),
    SourceKind.COMMUNITY_POST: frozenset({EvidenceKind.BODY_TEXT}),
}


# --- dates -------------------------------------------------------------------


class DatePrecision(StrEnum):
    DAY = "day"
    MONTH = "month"
    YEAR = "year"


class EventDateBasis(StrEnum):
    # A date in the source text tied to the event ("closed on March 3").
    EXPLICIT_IN_TEXT = "explicit_in_text"
    # "today announced" / "yesterday": the publication date, but only
    # because the source's own words say the event happened then.
    RELATIVE_TO_PUBLICATION = "relative_to_publication"
    # A post answering a thread that names the month it is for ("Ask HN: Who
    # is hiring? (October 2026)"): a statement of that month. The evidence is
    # the thread's title as published; month precision.
    THREAD_MONTH = "thread_month"


# --- failures ----------------------------------------------------------------


class SignalInvariant(StrEnum):
    """Why a contract object was rejected at construction."""

    NAIVE_DATETIME = "naive_datetime"
    EMPTY_TEXT = "empty_text"
    TEXT_TOO_LONG = "text_too_long"
    INVALID_REVISION_HASH = "invalid_revision_hash"
    INVALID_EVENT_DATE = "invalid_event_date"
    SOURCE_KIND_NOT_ALLOWED = "source_kind_not_allowed"
    PROVIDER_SEEN_NOT_ALLOWED = "provider_seen_not_allowed"
    DOMAIN_MISMATCH = "domain_mismatch"
    PARTICIPANT_NOT_ESTABLISHED = "participant_not_established"
    FIRST_PERSON_REQUIRES_FIRST_PARTY = "first_person_requires_first_party"
    NAMED_SUBJECT_REQUIRES_ALIAS = "named_subject_requires_alias"
    FIRST_PARTY_REQUIRES_COMPANY_SITE = "first_party_requires_company_site"
    PUBLISHER_RELATION_MISMATCH = "publisher_relation_mismatch"
    ROLE_REQUIRED = "role_required"
    ROLE_NOT_ALLOWED = "role_not_allowed"
    MISSING_EVIDENCE = "missing_evidence"
    TOO_MUCH_EVIDENCE = "too_much_evidence"
    DUPLICATE_EVIDENCE = "duplicate_evidence"
    EVIDENCE_KIND_MISMATCH = "evidence_kind_mismatch"
    EVIDENCE_REVISION_MISMATCH = "evidence_revision_mismatch"
    EVENT_DATE_NEEDS_PUBLICATION = "event_date_needs_publication"
    VERIFICATION_NOT_SUPPORTED = "verification_not_supported"
    INCOMPLETE_BOARD_REFERENCE = "incomplete_board_reference"
    RESOLUTION_NEEDS_PROOF = "resolution_needs_proof"


class InvalidSignalError(ValueError):
    def __init__(self, code: SignalInvariant, message: str) -> None:
        super().__init__(f"{code.value}: {message}")
        self.code = code
        self.message = message


class SignalFailureCode(StrEnum):
    """Why a provider, source or item was not (fully) collected. The public,
    generic vocabulary for collection failures - never a raw exception
    string. See DESIGN.md section 12."""

    UNSAFE_URL = "unsafe_url"
    REDIRECT_REJECTED = "redirect_rejected"
    RESPONSE_TOO_LARGE = "response_too_large"
    UNSUPPORTED_CONTENT = "unsupported_content"
    TIMEOUT = "timeout"
    NETWORK_ERROR = "network_error"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    UNEXPECTED_STATUS = "unexpected_status"
    RATE_GATE_UNAVAILABLE = "rate_gate_unavailable"
    ROBOTS_DISALLOWED = "robots_disallowed"
    ROBOTS_UNAVAILABLE = "robots_unavailable"
    MALFORMED_CONTENT = "malformed_content"
    BUDGET_EXHAUSTED = "budget_exhausted"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    ITEM_LIMIT_REACHED = "item_limit_reached"
    PERSIST_FAILED = "persist_failed"
    # No company name distinctive enough to search a third-party index by:
    # nothing was queried rather than risk another company's news.
    AMBIGUOUS_IDENTITY = "ambiguous_identity"
    UNEXPECTED_ERROR = "unexpected_error"


# Total over DiscoveryFailureReason (a test enforces it): SafeFetcher and
# discovery report in that vocabulary, signals report in their own.
_FETCH_FAILURE_CODES: dict[DiscoveryFailureReason, SignalFailureCode] = {
    DiscoveryFailureReason.INVALID_URL: SignalFailureCode.UNSAFE_URL,
    DiscoveryFailureReason.UNSAFE_URL: SignalFailureCode.UNSAFE_URL,
    DiscoveryFailureReason.DNS_FAILURE: SignalFailureCode.NETWORK_ERROR,
    DiscoveryFailureReason.CONNECT_TIMEOUT: SignalFailureCode.TIMEOUT,
    DiscoveryFailureReason.READ_TIMEOUT: SignalFailureCode.TIMEOUT,
    DiscoveryFailureReason.REDIRECT_REJECTED: SignalFailureCode.REDIRECT_REJECTED,
    DiscoveryFailureReason.TOO_MANY_REDIRECTS: SignalFailureCode.REDIRECT_REJECTED,
    DiscoveryFailureReason.RESPONSE_TOO_LARGE: SignalFailureCode.RESPONSE_TOO_LARGE,
    DiscoveryFailureReason.UNSUPPORTED_CONTENT: SignalFailureCode.UNSUPPORTED_CONTENT,
    DiscoveryFailureReason.MALFORMED_HTML: SignalFailureCode.MALFORMED_CONTENT,
    DiscoveryFailureReason.MALFORMED_ROBOTS: SignalFailureCode.MALFORMED_CONTENT,
    DiscoveryFailureReason.ROBOTS_DISALLOWED: SignalFailureCode.ROBOTS_DISALLOWED,
    DiscoveryFailureReason.ROBOTS_UNAVAILABLE: SignalFailureCode.ROBOTS_UNAVAILABLE,
    DiscoveryFailureReason.MALFORMED_SITEMAP: SignalFailureCode.MALFORMED_CONTENT,
    DiscoveryFailureReason.SITEMAP_LIMIT_REACHED: SignalFailureCode.ITEM_LIMIT_REACHED,
    DiscoveryFailureReason.DISCOVERY_BUDGET_EXHAUSTED: SignalFailureCode.BUDGET_EXHAUSTED,
}


def failure_code_for_fetch(reason: DiscoveryFailureReason) -> SignalFailureCode:
    return _FETCH_FAILURE_CODES[reason]


def failure_code_for_status(status_code: int) -> SignalFailureCode:
    if status_code in (404, 410):
        return SignalFailureCode.NOT_FOUND
    if status_code == 429:
        return SignalFailureCode.RATE_LIMITED
    if status_code >= 500:
        return SignalFailureCode.PROVIDER_UNAVAILABLE
    return SignalFailureCode.UNEXPECTED_STATUS


def is_source_gone_status(status_code: int) -> bool:
    """The only responses that count toward "this source was removed".
    Timeouts, 5xx, 429 and robots denials say nothing about removal."""
    return status_code in (404, 410)


# --- keys --------------------------------------------------------------------


def site_key(host: str) -> str:
    """A host as the root-site identity the scope policy uses: lowercased,
    trailing dot and a leading `www.` removed. Budgets and the first-party
    publisher check both key on this."""
    normalized = host.strip().lower().rstrip(".")
    return normalized[4:] if normalized.startswith("www.") else normalized


def source_key_for_url(normalized_url: str) -> str:
    """Source-item identity. The caller normalizes the URL (canonical URL
    when it is in scope, else the final URL) - this module does not parse
    URLs. Hashed so the key has a fixed size regardless of URL length."""
    if not normalized_url:
        raise InvalidSignalError(SignalInvariant.EMPTY_TEXT, "normalized_url is empty")
    return hashlib.sha256(f"url:{normalized_url}".encode()).hexdigest()


def make_claim_key(signal_type: SignalType, role: ClaimRole | None, claim_subject: str) -> str:
    """Distinguishes several claims of one type in one source item (a CTO
    joining and a CFO leaving). Deterministic, so re-reading the same item
    yields the same key; a correction that changes the subject yields a new
    one (DESIGN.md section 9)."""
    payload = "|".join(
        (signal_type.value, role.value if role else "", normalize_identity_text(claim_subject))
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


def plausible_published_at(
    published_at: datetime, *, observed_at: datetime, max_future_skew: timedelta
) -> bool:
    """False for CMS-default dates and dates after the observation (beyond
    clock skew). An implausible date is dropped, never repaired."""
    require_aware(published_at, "published_at")
    require_aware(observed_at, "observed_at")
    return MIN_PLAUSIBLE_PUBLISHED_AT <= published_at <= observed_at + max_future_skew


# --- contracts ---------------------------------------------------------------


@dataclass(frozen=True)
class PublishedAt:
    value: datetime
    source: PublishedAtSource

    def __post_init__(self) -> None:
        require_aware(self.value, "published_at")

    @property
    def utc_date(self) -> date:
        return self.value.astimezone(UTC).date()


@dataclass(frozen=True)
class EventDate:
    """When the event happened, as far as the source says. `start` is the
    first day of the period `precision` covers; `evidence` is the dating
    phrase as it appears in the source."""

    start: date
    precision: DatePrecision
    basis: EventDateBasis
    evidence: str

    def __post_init__(self) -> None:
        # datetime is a date subclass; a datetime here would carry a time
        # (and maybe a zone) this type deliberately does not have.
        if isinstance(self.start, datetime):
            raise InvalidSignalError(SignalInvariant.INVALID_EVENT_DATE, "start must be a date")
        if self.precision is DatePrecision.MONTH and self.start.day != 1:
            raise InvalidSignalError(
                SignalInvariant.INVALID_EVENT_DATE, "month precision must start on day 1"
            )
        if self.precision is DatePrecision.YEAR and (self.start.month, self.start.day) != (1, 1):
            raise InvalidSignalError(
                SignalInvariant.INVALID_EVENT_DATE, "year precision must start on January 1"
            )
        if (
            self.basis is EventDateBasis.RELATIVE_TO_PUBLICATION
            and self.precision is not DatePrecision.DAY
        ):
            raise InvalidSignalError(
                SignalInvariant.INVALID_EVENT_DATE, "a relative event date has day precision"
            )
        if self.basis is EventDateBasis.THREAD_MONTH and self.precision is not DatePrecision.MONTH:
            raise InvalidSignalError(
                SignalInvariant.INVALID_EVENT_DATE, "a thread's month has month precision"
            )
        require_text(self.evidence, "event date evidence", MAX_EXCERPT_CHARS)

    @property
    def end(self) -> date:
        """The last day the event could have happened on."""
        if self.precision is DatePrecision.DAY:
            return self.start
        if self.precision is DatePrecision.YEAR:
            return date(self.start.year, 12, 31)
        if self.start.month == 12:
            return date(self.start.year, 12, 31)
        return date(self.start.year, self.start.month + 1, 1) - timedelta(days=1)


@dataclass(frozen=True)
class SourceItem:
    """One observation of one source item. `url` is inert data: it is never
    fetched because it appears here. `revision_hash` is the sha256 of what
    was observed - the fetched content, or for a NEWS_INDEX_RECORD the
    provider's record - so evidence can name the exact revision it was
    checked against."""

    provider: SignalProvider
    kind: SourceKind
    url: str
    normalized_url: str
    publisher_host: str
    title: str
    observed_at: datetime
    revision_hash: str
    published_at: PublishedAt | None = None
    # A third-party index's "seen" time. Never a publication or event date.
    provider_seen_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.kind not in PROVIDER_SOURCE_KINDS[self.provider]:
            raise InvalidSignalError(
                SignalInvariant.SOURCE_KIND_NOT_ALLOWED,
                f"{self.provider.value} does not produce {self.kind.value}",
            )
        require_text(self.url, "url", MAX_URL_CHARS)
        require_text(self.normalized_url, "normalized_url", MAX_URL_CHARS)
        require_text(self.publisher_host, "publisher_host", 253)
        require_text(self.title, "title", MAX_TITLE_CHARS)
        require_aware(self.observed_at, "observed_at")
        _require_revision_hash(self.revision_hash)
        if self.provider_seen_at is not None:
            if self.kind is not SourceKind.NEWS_INDEX_RECORD:
                raise InvalidSignalError(
                    SignalInvariant.PROVIDER_SEEN_NOT_ALLOWED,
                    "only a news index record has a provider-seen time",
                )
            require_aware(self.provider_seen_at, "provider_seen_at")

    @property
    def source_key(self) -> str:
        return source_key_for_url(self.normalized_url)

    @property
    def is_fetched(self) -> bool:
        return self.kind in FETCHED_SOURCE_KINDS


@dataclass(frozen=True)
class IdentityAssessment:
    """How one source item relates to one company. `company_site` is the
    site_key of the root site the company's discovery resolved to; it is
    required to call anything first-party."""

    domain: str
    publisher_relation: PublisherRelation
    participant_basis: ParticipantBasis
    matched_alias: str | None = None
    company_site: str | None = None

    def __post_init__(self) -> None:
        require_text(self.domain, "domain", 253)
        if (
            self.participant_basis is ParticipantBasis.FIRST_PERSON_STATEMENT
            and self.publisher_relation is not PublisherRelation.FIRST_PARTY
        ):
            raise InvalidSignalError(
                SignalInvariant.FIRST_PERSON_REQUIRES_FIRST_PARTY,
                "only the company's own site can speak in the first person",
            )
        if self.participant_basis is ParticipantBasis.NAMED_SUBJECT and not (
            self.matched_alias and self.matched_alias.strip()
        ):
            raise InvalidSignalError(
                SignalInvariant.NAMED_SUBJECT_REQUIRES_ALIAS, "a named subject needs its alias"
            )
        if self.publisher_relation is PublisherRelation.FIRST_PARTY and not self.company_site:
            raise InvalidSignalError(
                SignalInvariant.FIRST_PARTY_REQUIRES_COMPANY_SITE,
                "first-party needs the company's resolved site",
            )

    @property
    def establishes_participant(self) -> bool:
        return self.participant_basis is not ParticipantBasis.NOT_ESTABLISHED


@dataclass(frozen=True)
class EvidenceExcerpt:
    """A short span from the source revision that made the rule fire.
    Bounded on purpose: enough to show why, never a reproduction."""

    text: str
    kind: EvidenceKind
    matched_rule: str
    revision_hash: str

    def __post_init__(self) -> None:
        require_text(self.text, "excerpt", MAX_EXCERPT_CHARS)
        require_text(self.matched_rule, "matched_rule", MAX_MATCHED_RULE_CHARS)
        _require_revision_hash(self.revision_hash)

    @property
    def text_sha256(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


@dataclass(frozen=True)
class SignalCandidate:
    """One claim from one source item about one company, after
    classification and before persistence. Every invariant is checked at
    construction - see the module docstring."""

    domain: str
    signal_type: SignalType
    identity: IdentityAssessment
    source: SourceItem
    title: str
    evidence: tuple[EvidenceExcerpt, ...]
    claim_role: ClaimRole | None = None
    # The span the claim is about (a person, product, partner), used only for
    # claim_key. Empty for a single-claim item.
    claim_subject: str = ""
    # The other party's name as written in the source. Not an identity.
    counterparty: str | None = None
    # Text from the source (feed summary, meta description). Never generated.
    description: str | None = None
    event_date: EventDate | None = None
    classifier_version: str = SIGNAL_CLASSIFIER_VERSION
    independent_verification: IndependentVerification = IndependentVerification.UNVERIFIED

    def __post_init__(self) -> None:
        self._check_identity()
        self._check_role()
        self._check_text()
        self._check_evidence()
        self._check_event_date()
        if self.independent_verification is not IndependentVerification.UNVERIFIED:
            raise InvalidSignalError(
                SignalInvariant.VERIFICATION_NOT_SUPPORTED,
                "this schema version cannot represent independent verification",
            )

    # --- derived provenance ----------------------------------------------

    @property
    def claim_key(self) -> str:
        return make_claim_key(self.signal_type, self.claim_role, self.claim_subject)

    @property
    def identity_key(self) -> tuple[str, SignalType, str, str]:
        """(domain, signal_type, source_key, claim_key) - the deduplication
        identity. Source-level only, by design."""
        return (self.domain, self.signal_type, self.source.source_key, self.claim_key)

    @property
    def claim_source(self) -> ClaimSource:
        if self.identity.publisher_relation is PublisherRelation.FIRST_PARTY:
            return ClaimSource.COMPANY_STATEMENT
        return THIRD_PARTY_CLAIM_SOURCES[self.source.provider]

    @property
    def evidence_check(self) -> EvidenceCheck:
        return _EVIDENCE_CHECK_BY_KIND[self.source.kind]

    # --- invariants ---------------------------------------------------------

    def _check_identity(self) -> None:
        identity = self.identity
        if identity.domain != self.domain:
            raise InvalidSignalError(
                SignalInvariant.DOMAIN_MISMATCH, "identity is for a different domain"
            )
        if not identity.establishes_participant:
            raise InvalidSignalError(
                SignalInvariant.PARTICIPANT_NOT_ESTABLISHED,
                "a publisher or a mention is not an event participant",
            )
        first_party_provider = self.source.provider is SignalProvider.FIRST_PARTY
        first_party_relation = identity.publisher_relation is PublisherRelation.FIRST_PARTY
        if first_party_provider != first_party_relation:
            raise InvalidSignalError(
                SignalInvariant.PUBLISHER_RELATION_MISMATCH,
                "only the first-party provider produces first-party items",
            )
        if identity.company_site is not None:
            on_company_site = site_key(self.source.publisher_host) == identity.company_site
            if on_company_site != first_party_relation:
                raise InvalidSignalError(
                    SignalInvariant.PUBLISHER_RELATION_MISMATCH,
                    "publisher host does not match the claimed relation",
                )

    def _check_role(self) -> None:
        allowed = ROLES_BY_TYPE.get(self.signal_type, frozenset())
        if allowed and self.claim_role not in allowed:
            raise InvalidSignalError(
                SignalInvariant.ROLE_REQUIRED,
                f"{self.signal_type.value} needs one of {sorted(r.value for r in allowed)}",
            )
        if not allowed and self.claim_role is not None:
            raise InvalidSignalError(
                SignalInvariant.ROLE_NOT_ALLOWED, f"{self.signal_type.value} carries no role"
            )

    def _check_text(self) -> None:
        require_text(self.title, "title", MAX_TITLE_CHARS)
        require_text(self.classifier_version, "classifier_version", 20)
        if len(self.claim_subject) > MAX_CLAIM_SUBJECT_CHARS:
            raise InvalidSignalError(SignalInvariant.TEXT_TOO_LONG, "claim_subject is too long")
        if self.counterparty is not None:
            require_text(self.counterparty, "counterparty", MAX_COUNTERPARTY_CHARS)
        if self.description is not None:
            require_text(self.description, "description", MAX_DESCRIPTION_CHARS)

    def _check_evidence(self) -> None:
        if not self.evidence:
            raise InvalidSignalError(SignalInvariant.MISSING_EVIDENCE, "a signal needs evidence")
        if len(self.evidence) > MAX_EXCERPTS_PER_SIGNAL:
            raise InvalidSignalError(
                SignalInvariant.TOO_MUCH_EVIDENCE,
                f"at most {MAX_EXCERPTS_PER_SIGNAL} excerpts per signal",
            )
        if len({excerpt.text_sha256 for excerpt in self.evidence}) != len(self.evidence):
            raise InvalidSignalError(SignalInvariant.DUPLICATE_EVIDENCE, "duplicate excerpt")
        for excerpt in self.evidence:
            if excerpt.revision_hash != self.source.revision_hash:
                raise InvalidSignalError(
                    SignalInvariant.EVIDENCE_REVISION_MISMATCH,
                    "evidence must come from the observed revision",
                )
            # Evidence must be of a kind the source can contain (e.g. never
            # "body text" from a feed entry).
            if excerpt.kind not in EVIDENCE_KINDS_BY_SOURCE[self.source.kind]:
                raise InvalidSignalError(
                    SignalInvariant.EVIDENCE_KIND_MISMATCH,
                    f"{excerpt.kind.value} evidence from a {self.source.kind.value}",
                )

    def _check_event_date(self) -> None:
        event_date = self.event_date
        if event_date is None or event_date.basis is EventDateBasis.EXPLICIT_IN_TEXT:
            return
        published = self.source.published_at
        if published is None:
            raise InvalidSignalError(
                SignalInvariant.EVENT_DATE_NEEDS_PUBLICATION,
                f"a {event_date.basis.value} event date needs a real publication date",
            )
        if event_date.basis is EventDateBasis.THREAD_MONTH:
            # A reply cannot be posted before the month its thread is for.
            if published.utc_date < event_date.start:
                raise InvalidSignalError(
                    SignalInvariant.INVALID_EVENT_DATE,
                    "a post cannot predate its thread's month",
                )
            return
        lag = published.utc_date - event_date.start
        if not timedelta(0) <= lag <= MAX_RELATIVE_EVENT_LAG:
            raise InvalidSignalError(
                SignalInvariant.INVALID_EVENT_DATE,
                "a relative event date must fall shortly before publication",
            )


_EVIDENCE_CHECK_BY_KIND: dict[SourceKind, EvidenceCheck] = {
    SourceKind.WEB_PAGE: EvidenceCheck.EXCERPT_IN_FETCHED_PAGE,
    SourceKind.FEED_ITEM: EvidenceCheck.EXCERPT_IN_FETCHED_FEED,
    SourceKind.NEWS_INDEX_RECORD: EvidenceCheck.PROVIDER_METADATA_ONLY,
    SourceKind.COMMUNITY_POST: EvidenceCheck.EXCERPT_IN_FETCHED_POST,
}


# --- helpers -----------------------------------------------------------------


def require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise InvalidSignalError(SignalInvariant.NAIVE_DATETIME, f"{name} must be timezone-aware")


def require_text(value: str, name: str, max_chars: int) -> None:
    if not value or not value.strip():
        raise InvalidSignalError(SignalInvariant.EMPTY_TEXT, f"{name} is empty")
    if len(value) > max_chars:
        raise InvalidSignalError(SignalInvariant.TEXT_TOO_LONG, f"{name} exceeds {max_chars}")


def _require_revision_hash(value: str) -> None:
    if not _SHA256_HEX.match(value):
        raise InvalidSignalError(
            SignalInvariant.INVALID_REVISION_HASH, "revision hash must be sha256 hex"
        )
