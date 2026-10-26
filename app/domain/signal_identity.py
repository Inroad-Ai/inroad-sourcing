"""Pure domain types for tying a third-party item to a company's domain
(DESIGN.md section 19). A *mention* is what one revision of a source item
names; a *resolution* is one decision about which domain, if any, that
mention is, with the proof it rests on. A signal from such an item may only
exist for a domain a current resolution resolved to.

Resolutions are decisions, not facts about the company: a later decision
supersedes an earlier one by being newer, and none is ever rewritten."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.domain.extraction import normalize_identity_text
from app.domain.signals import (
    MAX_URL_CHARS,
    InvalidSignalError,
    SignalInvariant,
    require_aware,
    require_text,
)

MAX_MENTION_NAME_CHARS = 200
MAX_MENTION_LINKS = 10
MAX_PROOF_STEPS = 6
MAX_PROOF_VALUE_CHARS = MAX_URL_CHARS
MAX_RESOLVER_VERSION_CHARS = 20


class MentionKind(StrEnum):
    COMPANY = "company"  # a company the item names as the party it is about


class ResolutionStatus(StrEnum):
    RESOLVED = "resolved"  # the mention is this domain, with proof
    AMBIGUOUS = "ambiguous"  # a candidate domain, but the proof does not settle it
    REJECTED = "rejected"  # the candidate is not the mentioned company, or there is none


class ResolutionMethod(StrEnum):
    # A link in the item leads to a site whose own name matches the mention.
    ITEM_LINK_SITE_NAME = "item_link_site_name"


class ProofKind(StrEnum):
    ITEM_LINK = "item_link"  # the link as it appears in the item
    SITE_URL = "site_url"  # the company site the link led to
    SITE_NAME = "site_name"  # the name that site gives itself
    # The homepage title, when the site declares no name: weaker, so only an
    # exact match counts and a mismatch says nothing.
    SITE_TITLE = "site_title"


@dataclass(frozen=True)
class MentionLink:
    """A link exactly as the item carries it: inert data, never fetched
    because it is stored. `board_*` is set when it points at a known ATS
    board."""

    url: str
    host: str
    board_provider: str | None = None
    board_token: str | None = None

    def __post_init__(self) -> None:
        require_text(self.url, "link url", MAX_URL_CHARS)
        require_text(self.host, "link host", 253)
        if (self.board_provider is None) != (self.board_token is None):
            raise InvalidSignalError(
                SignalInvariant.INCOMPLETE_BOARD_REFERENCE,
                "a board needs both its provider and its token",
            )


@dataclass(frozen=True)
class Mention:
    name: str
    links: tuple[MentionLink, ...] = ()
    kind: MentionKind = MentionKind.COMPANY

    def __post_init__(self) -> None:
        require_text(self.name, "mention name", MAX_MENTION_NAME_CHARS)
        if len(self.links) > MAX_MENTION_LINKS:
            raise InvalidSignalError(
                SignalInvariant.TEXT_TOO_LONG, f"at most {MAX_MENTION_LINKS} links"
            )

    @property
    def mention_key(self) -> str:
        """The same name in a later revision has the same key, so a decision
        about it can be found again; spacing and case do not matter."""
        payload = f"{self.kind.value}|{normalize_identity_text(self.name)}"
        return hashlib.sha256(payload.encode()).hexdigest()[:32]


@dataclass(frozen=True)
class ProofStep:
    kind: ProofKind
    value: str

    def __post_init__(self) -> None:
        require_text(self.value, f"{self.kind.value} proof", MAX_PROOF_VALUE_CHARS)


@dataclass(frozen=True)
class Resolution:
    """`domain` is the candidate the decision is about: required to resolve,
    optional otherwise (a rejection may have had no candidate at all)."""

    status: ResolutionStatus
    method: ResolutionMethod
    decided_at: datetime
    resolver_version: str
    domain: str | None = None
    proof: tuple[ProofStep, ...] = ()

    def __post_init__(self) -> None:
        require_aware(self.decided_at, "decided_at")
        require_text(self.resolver_version, "resolver_version", MAX_RESOLVER_VERSION_CHARS)
        if self.domain is not None:
            require_text(self.domain, "domain", 253)
        if len(self.proof) > MAX_PROOF_STEPS:
            raise InvalidSignalError(
                SignalInvariant.TEXT_TOO_LONG, f"at most {MAX_PROOF_STEPS} proof steps"
            )
        if self.status is ResolutionStatus.RESOLVED and (self.domain is None or not self.proof):
            raise InvalidSignalError(
                SignalInvariant.RESOLUTION_NEEDS_PROOF,
                "a resolution needs its domain and its proof",
            )
