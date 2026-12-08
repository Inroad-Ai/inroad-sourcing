"""Pure types for runtime search: the extra look discovery always takes
beside its ATS queries, in the job index and in register leads. No data
beyond the discovery request's roles, skills and places goes in, and nothing
here is proof: every candidate still goes through CandidateProof before it
is returned."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum

from app.domain.company_discovery import Candidate, DiscoveryRequest


class SearchTrack(StrEnum):
    INDEX = "index"
    REGISTER = "register"


@dataclass(frozen=True)
class RuntimeSearchRequest:
    roles: tuple[str, ...]
    keywords: tuple[str, ...] = ()
    locations: tuple[str, ...] = ()
    remote: bool = False

    @classmethod
    def from_discovery(cls, request: DiscoveryRequest) -> RuntimeSearchRequest:
        return cls(
            roles=request.roles,
            keywords=request.keywords,
            locations=request.locations,
            remote=request.remote,
        )

    @property
    def terms(self) -> tuple[str, ...]:
        seen: dict[str, str] = {}
        for term in (*self.roles, *self.keywords):
            seen.setdefault(term.strip().lower(), term.strip())
        return tuple(t for key, t in seen.items() if key)


@dataclass(frozen=True)
class RuntimeSearchPolicy:
    timeout_seconds: float = 30.0
    max_candidates: int = 40
    max_rows_per_track: int = 20
    # Postings last seen on their board within this window count as current.
    index_window: timedelta = timedelta(days=7)


@dataclass(frozen=True)
class RuntimeCandidate:
    track: SearchTrack
    candidate: Candidate

    @property
    def domain(self) -> str | None:
        return self.candidate.domain

    @property
    def company_name(self) -> str | None:
        return self.candidate.company_name

    @property
    def evidence_url(self) -> str | None:
        return self.candidate.evidence[0].url if self.candidate.evidence else None


@dataclass
class RuntimeSearchResult:
    candidates: list[RuntimeCandidate] = field(default_factory=list)
    # Tracks that failed or timed out, by name; never an error message.
    failed_tracks: list[str] = field(default_factory=list)
