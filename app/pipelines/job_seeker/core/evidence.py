"""What the opportunity index holds, as pure rules.

One row is one piece of evidence that a company may hire: an opening read from
its own board, a person's public statement that they are hiring, or fresh
funding. Each has a tier, which is what a user is told it is:

- open_role: a real opening we read from the company's own board.
- likely_hiring: someone with a reason to know says they are hiring.
- early_signal: the conditions for hiring are there (money just arrived).

No SQLAlchemy, no network. Identity is already proven by the time evidence
gets here: every row belongs to a domain that a board link, a site match or a
recorded proof tied to the company (sourcing CLAUDE.md: never guess a domain).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from app.utils.countries import country_code


class EvidenceType(StrEnum):
    OPEN_ROLE = "open_role"
    HIRING_POST = "hiring_post"
    FUNDING = "funding"


class Tier(StrEnum):
    OPEN_ROLE = "open_role"
    LIKELY_HIRING = "likely_hiring"
    EARLY_SIGNAL = "early_signal"


class Status(StrEnum):
    ACTIVE = "active"
    EXPIRED = "expired"


TIER_OF: dict[EvidenceType, Tier] = {
    EvidenceType.OPEN_ROLE: Tier.OPEN_ROLE,
    EvidenceType.HIRING_POST: Tier.LIKELY_HIRING,
    EvidenceType.FUNDING: Tier.EARLY_SIGNAL,
}

# How long each kind of evidence stays worth showing, counted from what the
# kind is dated by: an opening from when its board last showed it, a post or a
# round from the day it was made. Funding usually pays for hires over the next
# months; a hiring post goes stale in weeks (the HN thread window is 45 days).
FRESH_FOR: dict[EvidenceType, timedelta] = {
    EvidenceType.OPEN_ROLE: timedelta(days=7),
    EvidenceType.HIRING_POST: timedelta(days=45),
    EvidenceType.FUNDING: timedelta(days=120),
}

MAX_TOKENS = 60
MAX_EXCERPT_CHARS = 500
_WORD = re.compile(r"[a-z0-9+#]+")


def tier_for(evidence_type: EvidenceType) -> Tier:
    return TIER_OF[evidence_type]


def tokens(text: str | None, *, limit: int = MAX_TOKENS) -> tuple[str, ...]:
    """The distinct words of `text` longer than two characters, in order. The
    same rule matching uses for a role (services/job_index.title_terms), so a
    role matches a title when every word of the role is among its tokens."""
    seen: dict[str, None] = {}
    for word in _WORD.findall((text or "").lower()):
        if len(word) > 2:
            seen.setdefault(word, None)
        if len(seen) == limit:
            break
    return tuple(seen)


def countries_of(*places: object) -> tuple[str, ...]:
    """ISO codes the given places name (a code, a country, "City, Country");
    unknown places add nothing, they are never guessed."""
    found: dict[str, None] = {}
    for place in places:
        code = country_code(place)
        if code:
            found.setdefault(code, None)
    return tuple(found)


def fresh_until(
    evidence_type: EvidenceType, *, event_at: datetime | None, observed_at: datetime
) -> datetime:
    """When the evidence stops being shown. Openings count from the last time
    their board showed them; the rest from the day they were made, else from
    when we saw them."""
    base = observed_at if evidence_type is EvidenceType.OPEN_ROLE else (event_at or observed_at)
    return _aware(base) + FRESH_FOR[evidence_type]


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class EvidenceIn:
    """One piece of evidence, ready to store. `(source, external_ref)` is its
    identity: the same posting or post is one row however often it is seen."""

    domain: str
    evidence_type: EvidenceType
    source: str
    external_ref: str
    title: str
    url: str | None
    observed_at: datetime
    excerpt: str | None = None
    role_tokens: tuple[str, ...] = ()
    countries: tuple[str, ...] = ()
    locations: tuple[str, ...] = ()
    workplace_type: str | None = None
    event_at: datetime | None = None

    @property
    def tier(self) -> Tier:
        return tier_for(self.evidence_type)

    @property
    def fresh_until(self) -> datetime:
        return fresh_until(self.evidence_type, event_at=self.event_at, observed_at=self.observed_at)
