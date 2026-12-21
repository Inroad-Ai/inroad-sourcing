"""Domain contracts for people and contact evidence (PR #8). Pure: no
SQLAlchemy, httpx, Pydantic or Redis. See docs/people/DESIGN.md.

Four concepts are kept apart on purpose (DESIGN.md section 4): a person
(an identity, scoped to one domain), their affiliation with that domain,
the roles a page gave them, and the contact channels a page published for
them. A title is a dated observation of a role, never a property of the
person; an email or profile URL is never an identity key.

This module holds the enums, the length limits, and the PeopleBatch
contract a provider hands to persistence. The contract re-checks the
invariants a later stage could otherwise break by accident: nothing is
"verified", every observation cites a page revision in the batch, a page
that cites a person lists them, and an email is never anything but what a
first-party page published."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from app.domain.people_attestation import PageAttestation


class PeopleProvider(StrEnum):
    # The only provider. A vendor provider is deliberately not a member
    # (DESIGN.md D1): vendor results would be user-private and must never
    # enter the shared sourcing tables.
    FIRST_PARTY = "first_party"


class AffiliationKind(StrEnum):
    STAFF = "staff"
    BOARD = "board"
    # Only under an explicit first-party "Advisors"/"Advisory board"
    # section - never inferred from a title word (DESIGN.md D10).
    ADVISOR = "advisor"


class ChannelKind(StrEnum):
    EMAIL = "email"
    PROFILE_LINK = "profile_link"


class ChannelSubject(StrEnum):
    PERSON = "person"
    # A role inbox (press@, careers@) belongs to the company, not a person.
    COMPANY = "company"


class ChannelOrigin(StrEnum):
    PAGE_MAILTO = "page_mailto"
    PAGE_TEXT = "page_text"
    PAGE_JSONLD = "page_jsonld"
    PAGE_LINK = "page_link"


class Verification(StrEnum):
    # The only value. Sourcing never verifies a contact (no SMTP, no MX, no
    # vendor) - the schema cannot express anything else.
    UNVERIFIED = "unverified"


class ExtractionMethod(StrEnum):
    JSONLD_PERSON = "jsonld_person"
    MICRODATA_PERSON = "microdata_person"
    REPEATED_CARD = "repeated_card"


class ProfileHost(StrEnum):
    LINKEDIN = "linkedin.com"
    GITHUB = "github.com"
    X = "x.com"
    TWITTER = "twitter.com"


class RoleFunction(StrEnum):
    """What the published title's words say the role is about. A label of
    the text, not a judgment - ranking lives in inroad-intelligence (D2)."""

    EXECUTIVE = "executive"
    ENGINEERING = "engineering"
    PRODUCT = "product"
    DESIGN = "design"
    DATA = "data"
    SECURITY = "security"
    SALES = "sales"
    MARKETING = "marketing"
    CUSTOMER = "customer"
    PEOPLE = "people"
    RECRUITING = "recruiting"
    FINANCE = "finance"
    LEGAL = "legal"
    OPERATIONS = "operations"
    # The title names more than one function ("VP Sales & Marketing").
    OTHER = "other"
    UNKNOWN = "unknown"


class RoleSeniority(StrEnum):
    FOUNDER = "founder"
    C_LEVEL = "c_level"
    VP = "vp"
    HEAD_OR_DIRECTOR = "head_or_director"
    MANAGER = "manager"
    INDIVIDUAL = "individual"
    UNKNOWN = "unknown"


class ListingStatus(StrEnum):
    """Derived at read time from sightings and absences (people_listing),
    never stored. Not being listed is not the same as having left."""

    LISTED = "listed"
    NO_LONGER_LISTED = "no_longer_listed"
    UNKNOWN = "unknown"


class Currency(StrEnum):
    """Derived at read time (people_currency), never stored."""

    CURRENT = "current"
    STALE = "stale"
    SUPERSEDED = "superseded"
    NO_LONGER_LISTED = "no_longer_listed"


# Text limits. Persistence mirrors these with CHECK constraints (Stage 2).
MAX_DISPLAY_NAME_CHARS = 120
MAX_TITLE_CHARS = 200
MAX_EMAIL_CHARS = 254
MAX_PROFILE_URL_CHARS = 300
MAX_PAGE_URL_CHARS = 2048
MAX_EXCERPT_CHARS = 300
MAX_EXCERPTS_PER_TARGET = 2
MAX_CHANNELS_PER_PERSON = 3

# Bumped on any extraction rule change (Stage 3), with negative tests.
PEOPLE_EXTRACTOR_VERSION = "v2"

_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class PeopleInvariantError(ValueError):
    """A people observation broke a contract invariant. The message names
    the rule, never the offending value - values are personal data."""


def is_key_hex(value: str) -> bool:
    return bool(_HEX64.match(value))


def _require(condition: bool, rule: str) -> None:
    if not condition:
        raise PeopleInvariantError(rule)


def _require_aware(value: datetime, rule: str) -> None:
    _require(value.tzinfo is not None and value.utcoffset() is not None, rule)


@dataclass(frozen=True)
class EvidenceRef:
    """Why an observation exists: a short excerpt from one revision of one
    first-party page, and how it was extracted."""

    page_url: str
    revision_hash: str
    method: ExtractionMethod
    extractor_version: str
    excerpt: str

    def __post_init__(self) -> None:
        _require(0 < len(self.page_url) <= MAX_PAGE_URL_CHARS, "evidence page url length")
        _require(is_key_hex(self.revision_hash), "evidence revision hash format")
        _require(bool(self.extractor_version), "evidence extractor version")
        _require(
            0 < len(self.excerpt) <= MAX_EXCERPT_CHARS,
            f"evidence excerpt must be 1-{MAX_EXCERPT_CHARS} chars",
        )


def _check_evidence(evidence: tuple[EvidenceRef, ...], what: str) -> None:
    _require(bool(evidence), f"{what} needs evidence")
    per_revision: dict[tuple[str, str], int] = {}
    for ref in evidence:
        slot = (ref.page_url, ref.revision_hash)
        per_revision[slot] = per_revision.get(slot, 0) + 1
    _require(
        max(per_revision.values()) <= MAX_EXCERPTS_PER_TARGET,
        f"{what}: at most {MAX_EXCERPTS_PER_TARGET} excerpts per revision",
    )


@dataclass(frozen=True)
class ObservedRole:
    title: str
    title_key: str
    function: RoleFunction
    seniority: RoleSeniority
    lexicon_version: str
    evidence: tuple[EvidenceRef, ...]

    def __post_init__(self) -> None:
        _require(0 < len(self.title) <= MAX_TITLE_CHARS, "role title length")
        _require(is_key_hex(self.title_key), "role title key format")
        _require(bool(self.lexicon_version), "role lexicon version")
        _check_evidence(self.evidence, "role")


@dataclass(frozen=True)
class ObservedAffiliation:
    kind: AffiliationKind
    roles: tuple[ObservedRole, ...]
    evidence: tuple[EvidenceRef, ...]

    def __post_init__(self) -> None:
        _check_evidence(self.evidence, "affiliation")
        keys = [role.title_key for role in self.roles]
        _require(len(keys) == len(set(keys)), "one role per title key per affiliation")


@dataclass(frozen=True)
class ObservedChannel:
    subject: ChannelSubject
    kind: ChannelKind
    value: str
    value_key: str
    origin: ChannelOrigin
    evidence: tuple[EvidenceRef, ...]
    verification: Verification = Verification.UNVERIFIED

    def __post_init__(self) -> None:
        _require(self.verification is Verification.UNVERIFIED, "channels are never verified")
        limit = MAX_EMAIL_CHARS if self.kind is ChannelKind.EMAIL else MAX_PROFILE_URL_CHARS
        _require(0 < len(self.value) <= limit, "channel value length")
        _require(0 < len(self.value_key) <= limit, "channel value key length")
        if self.kind is ChannelKind.EMAIL:
            _require(self.origin is not ChannelOrigin.PAGE_LINK, "an email is not a page link")
        else:
            _require(
                self.subject is ChannelSubject.PERSON,
                "a profile link belongs to a person, never the company",
            )
            _require(
                self.origin in (ChannelOrigin.PAGE_LINK, ChannelOrigin.PAGE_JSONLD),
                "a profile link comes from a link or JSON-LD sameAs",
            )
        _check_evidence(self.evidence, "channel")


@dataclass(frozen=True)
class ObservedPerson:
    domain: str
    name_key: str
    display_name: str
    affiliations: tuple[ObservedAffiliation, ...]
    channels: tuple[ObservedChannel, ...] = ()

    def __post_init__(self) -> None:
        _require(bool(self.domain), "person domain")
        _require(is_key_hex(self.name_key), "person name key format")
        _require(0 < len(self.display_name) <= MAX_DISPLAY_NAME_CHARS, "display name length")
        _require(bool(self.affiliations), "a person is observed through an affiliation")
        kinds = [affiliation.kind for affiliation in self.affiliations]
        _require(len(kinds) == len(set(kinds)), "one affiliation per kind")
        _require(
            all(channel.subject is ChannelSubject.PERSON for channel in self.channels),
            "a person carries person channels only",
        )
        _require(len(self.channels) <= MAX_CHANNELS_PER_PERSON, "too many channels for a person")
        channel_keys = [(channel.kind, channel.value_key) for channel in self.channels]
        _require(len(channel_keys) == len(set(channel_keys)), "duplicate channel")

    def evidence(self) -> tuple[EvidenceRef, ...]:
        refs: list[EvidenceRef] = []
        for affiliation in self.affiliations:
            refs.extend(affiliation.evidence)
            for role in affiliation.roles:
                refs.extend(role.evidence)
        for channel in self.channels:
            refs.extend(channel.evidence)
        return tuple(refs)


@dataclass(frozen=True)
class PageObservation:
    """One revision of one first-party page as read in this run. Carries no
    page content - only which (domain-scoped) names it listed. `complete`
    means the page was read untruncated, people were found, and no
    extraction limit was hit: only a complete revision can count a
    previously listed person as absent (people_listing)."""

    normalized_url: str
    revision_hash: str
    complete: bool
    listed_name_keys: frozenset[str] = field(default_factory=frozenset)
    # The extractor version that parsed the page; a complete page records it.
    extractor_version: str | None = None
    # D21: issued by the attempt's attestor for a page fetched and confidently
    # parsed in that attempt. Persistence records a qualifying observation
    # (D20) only for a complete page whose attestation verifies; a caller
    # cannot make one by constructing this object. Never persisted or shown.
    attestation: PageAttestation | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _require(0 < len(self.normalized_url) <= MAX_PAGE_URL_CHARS, "page url length")
        _require(
            not self.complete or bool(self.extractor_version),
            "a complete page records its extractor version",
        )
        _require(self.attestation is None or self.complete, "only a complete page is attested")
        _require(
            self.extractor_version is None or 0 < len(self.extractor_version) <= 16,
            "extractor version length",
        )
        _require(is_key_hex(self.revision_hash), "page revision hash format")
        _require(all(is_key_hex(key) for key in self.listed_name_keys), "listed name key format")


@dataclass(frozen=True)
class PeopleBatch:
    """Everything one provider observed for one domain in one run. Stage 2
    persists it in one fenced transaction; this contract is what makes it
    safe to persist without re-reading anything."""

    domain: str
    provider: PeopleProvider
    observed_at: datetime
    pages: tuple[PageObservation, ...]
    people: tuple[ObservedPerson, ...] = ()
    company_channels: tuple[ObservedChannel, ...] = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.provider, PeopleProvider), "provider must be a PeopleProvider")
        _require_aware(self.observed_at, "observed_at must be timezone-aware")
        page_urls = [page.normalized_url for page in self.pages]
        _require(len(page_urls) == len(set(page_urls)), "one revision per page per batch")
        revisions = {(page.normalized_url, page.revision_hash): page for page in self.pages}

        name_keys = [person.name_key for person in self.people]
        _require(len(name_keys) == len(set(name_keys)), "one person per name key per batch")
        for person in self.people:
            _require(person.domain == self.domain, "person belongs to the batch domain")
            for ref in person.evidence():
                page = revisions.get((ref.page_url, ref.revision_hash))
                _require(page is not None, "evidence cites a page revision in the batch")
                assert page is not None
                _require(
                    person.name_key in page.listed_name_keys,
                    "a page cited for a person lists that person",
                )

        _require(
            all(channel.subject is ChannelSubject.COMPANY for channel in self.company_channels),
            "company channels have the company subject",
        )
        company_keys = [(channel.kind, channel.value_key) for channel in self.company_channels]
        _require(len(company_keys) == len(set(company_keys)), "duplicate company channel")
        for channel in self.company_channels:
            for ref in channel.evidence:
                _require(
                    (ref.page_url, ref.revision_hash) in revisions,
                    "evidence cites a page revision in the batch",
                )

        # A channel value belongs to at most one owner in a batch: an address
        # in two people's cards was already dropped by identity resolution,
        # and a person's address is never also a company inbox.
        owners: dict[tuple[ChannelKind, str], str] = {}
        for person in self.people:
            for channel in person.channels:
                slot = (channel.kind, channel.value_key)
                _require(slot not in owners, "a channel has at most one owner")
                owners[slot] = person.name_key
        company_slots = {(channel.kind, channel.value_key) for channel in self.company_channels}
        _require(not company_slots & owners.keys(), "a channel has at most one owner")
