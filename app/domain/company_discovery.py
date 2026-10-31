"""Pure types for public company discovery: turning a structured,
non-sensitive request ("companies hiring backend engineers, remote, Python")
into candidate companies with official domains.

Discovery is its own collection mode with its own policy. Unlike official-
site research it searches the open web, because the company and its domain
are not known yet - but it never fetches a result page: hits are data from
the search provider, and each candidate's own site is researched later by a
normal research run under that run's domain containment.

No user data reaches this service: the request carries roles, a few skill
keywords, coarse locations and a remote flag. Never a resume, a name, an
email or a free-text profile."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

DISCOVERY_SCHEMA_VERSION = 1


class CandidateSource(StrEnum):
    # A posting on a Greenhouse/Lever/Ashby board: a real, current listing.
    ATS_BOARD = "ats_board"
    # A careers/jobs page on what is taken to be the company's own site.
    COMPANY_SITE = "company_site"
    # A listing on a third-party job board naming the employer.
    JOB_BOARD = "job_board"


class Resolution(StrEnum):
    # The domain is the hit's own host (a first-party careers page).
    HIT_HOST = "hit_host"
    # A board this service already associated with a domain from that
    # domain's own site (sourcing.domain_job_boards).
    KNOWN_BOARD = "known_board"
    # A name search whose first non-third-party result matches the name.
    NAME_SEARCH = "name_search"


class RejectReason(StrEnum):
    UNIDENTIFIED_EMPLOYER = "unidentified_employer"
    IRRELEVANT = "irrelevant"
    UNSAFE_DOMAIN = "unsafe_domain"
    UNRESOLVED = "unresolved"
    NAME_DOMAIN_MISMATCH = "name_domain_mismatch"
    EXCLUDED = "excluded"
    BUDGET = "budget"
    AGGREGATOR = "aggregator"


@dataclass(frozen=True)
class DiscoveryRequest:
    roles: tuple[str, ...]
    keywords: tuple[str, ...] = ()
    locations: tuple[str, ...] = ()
    remote: bool = False
    max_candidates: int = 10
    # Domains the caller already has: skipped, never resolved again.
    exclude_domains: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiscoveryPolicy:
    # Billable Olostep requests per run, retries included.
    max_calls: int = 8
    # Searches spent on queries; the rest of the budget resolves names.
    max_query_searches: int = 4
    max_hits_per_query: int = 10
    # Olostep requests in flight at once for one run (queries, then names).
    max_concurrent_searches: int = 4
    search_cache_ttl_seconds: int = 6 * 3600
    resolution_cache_ttl_seconds: int = 7 * 24 * 3600
    deadline_seconds: float = 90.0


DEFAULT_DISCOVERY_POLICY = DiscoveryPolicy()


@dataclass(frozen=True)
class HitEvidence:
    url: str
    title: str | None
    snippet: str | None
    query_index: int


@dataclass
class Candidate:
    """One company. `domain` is None until resolved."""

    source: CandidateSource
    company_name: str | None
    domain: str | None = None
    resolution: Resolution | None = None
    ats_provider: str | None = None
    ats_token: str | None = None
    role_titles: list[str] = field(default_factory=list)
    evidence: list[HitEvidence] = field(default_factory=list)

    @property
    def confidence(self) -> str:
        # A first-party host or a board the company's own site links to is
        # strong; a name search is a match by name, which can collide.
        return (
            "high" if self.resolution in (Resolution.HIT_HOST, Resolution.KNOWN_BOARD) else "medium"
        )


@dataclass
class DiscoveryUsage:
    max_calls: int = 0
    calls: int = 0
    query_searches: int = 0
    resolution_searches: int = 0
    cache_hits: int = 0
    failures: int = 0

    def to_dict(self) -> dict:
        return {
            "provider": "olostep",
            "max_calls": self.max_calls,
            "calls": self.calls,
            "query_searches": self.query_searches,
            "resolution_searches": self.resolution_searches,
            "cache_hits": self.cache_hits,
            "failures": self.failures,
        }


@dataclass
class DiscoveryResult:
    candidates: list[Candidate]
    queries: list[str]
    hits_seen: int
    rejected: dict[str, int]
    usage: DiscoveryUsage
    warnings: list[str] = field(default_factory=list)
    # utils.timing.StageTimings entries: {stage, at_ms, ms, ...attributes}.
    timings: list[dict] = field(default_factory=list)
    schema_version: int = DISCOVERY_SCHEMA_VERSION


class DiscoveryErrorCode(StrEnum):
    COLLECTION_DISABLED = "collection_disabled"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    ABANDONED = "abandoned"
    DISPATCH_FAILED = "dispatch_failed"
    DISPATCH_LOST = "dispatch_lost"
    UNEXPECTED_ERROR = "unexpected_error"


DISCOVERY_ERROR_MESSAGES = {
    DiscoveryErrorCode.COLLECTION_DISABLED: "Company discovery is turned off.",
    DiscoveryErrorCode.PROVIDER_UNAVAILABLE: "The search provider is not available.",
    DiscoveryErrorCode.DEADLINE_EXCEEDED: "Discovery did not finish in time.",
    DiscoveryErrorCode.ABANDONED: "Discovery was interrupted too many times.",
    DiscoveryErrorCode.DISPATCH_FAILED: "Discovery could not be queued.",
    DiscoveryErrorCode.DISPATCH_LOST: "Discovery was queued but never started.",
    DiscoveryErrorCode.UNEXPECTED_ERROR: "Discovery failed unexpectedly.",
}
DISCOVERY_RETRYABLE = frozenset(
    {
        DiscoveryErrorCode.DEADLINE_EXCEEDED,
        DiscoveryErrorCode.DISPATCH_FAILED,
        DiscoveryErrorCode.DISPATCH_LOST,
        DiscoveryErrorCode.UNEXPECTED_ERROR,
    }
)
DISCOVERY_JOB_NAME = "discover_companies"
DISCOVERY_MAX_ATTEMPTS = 2


def discovery_job_id(run_id: object, attempt: int) -> str:
    return f"discovery:{run_id}:{attempt}"
