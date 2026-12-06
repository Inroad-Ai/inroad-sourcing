"""Pure types for runtime search: the wider look discovery takes when the
job index answers too few candidates. No data beyond the discovery request's
roles, skills and places goes in, and nothing here is proof: every
candidate still goes through CandidateProof before it is returned."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from app.domain.company_discovery import Candidate, DiscoveryRequest


class SearchTrack(StrEnum):
    INDEX = "index"
    WEB = "web"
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
    max_olostep_calls: int = 6
    max_candidates: int = 40
    max_web_queries: int = 3
    max_hits_per_query: int = 10
    max_rows_per_track: int = 20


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
    olostep_calls: int = 0
