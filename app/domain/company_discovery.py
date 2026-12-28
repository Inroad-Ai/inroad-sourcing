"""Pure types for public company discovery: turning a structured,
non-sensitive request ("companies hiring backend engineers, remote, Python")
into candidate companies with official domains.

Discovery is its own collection mode with its own policy. Unlike official-
site research it searches the open web, because the company and its domain
are not known yet. It never fetches a hit's URL. What it does fetch, to
prove a candidate before it is returned (app/services/candidate_proof.py):
the candidate's ATS board through the ATS adapters, the board's public page,
and the home and careers pages of the domain it is checking, robots.txt
first. A candidate that cannot be proven is rejected, never guessed.

No user data reaches this service: the request carries roles, a few skill
keywords, coarse locations and a remote flag. Never a resume, a name, an
email or a free-text profile."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from app.domain.job_board import NormalizedJob

DISCOVERY_SCHEMA_VERSION = 2


class CandidateSource(StrEnum):
    # A posting on a Greenhouse/Lever/Ashby board: a real, current listing.
    ATS_BOARD = "ats_board"
    # A careers/jobs page on what is taken to be the company's own site.
    COMPANY_SITE = "company_site"
    # A listing on a third-party job board naming the employer.
    JOB_BOARD = "job_board"
    # A search result whose link is unreadable (a search engine redirect) but
    # whose title names the employer.
    SEARCH_TITLE = "search_title"
    # An open posting already in this service's own job index.
    INDEX = "index"
    # An employer a model read off open-web search results (any job site
    # or careers page), quoted from the result itself.
    OPEN_WEB = "open_web"
    # An open posting from a free live job search that names the employer's
    # own website (app/discovery/live_jobs.py).
    LIVE_JOBS = "live_jobs"


class Resolution(StrEnum):
    """How the candidate's domain was proven to own its board. Every value
    but KNOWN_BOARD is also the domain_job_boards discovery_source written
    for the pair, strongest first."""

    # Already associated in sourcing.domain_job_boards.
    KNOWN_BOARD = "known_board"
    # The domain's careers page links or embeds the board.
    CAREERS_PAGE_LINK = "careers_page_link"
    # The board's own page names the domain.
    BOARD_SITE_LINK = "board_site_link"
    # The domain's home page links or embeds the board.
    SITE_LINK = "site_link"
    # A posting on the board links the domain, whose name matches.
    POSTING_LINK = "posting_link"
    # No ATS board: the domain's own careers page lists the opening.
    CAREERS_PAGE_POSTING = "careers_page_posting"
    # A register lead with no board: only its site answered. No open role
    # is verified.
    DOMAIN_CHECK = "domain_check"


class RejectReason(StrEnum):
    UNIDENTIFIED_EMPLOYER = "unidentified_employer"
    IRRELEVANT = "irrelevant"
    UNSAFE_DOMAIN = "unsafe_domain"
    UNRESOLVED = "unresolved"
    NAME_DOMAIN_MISMATCH = "name_domain_mismatch"
    EXCLUDED = "excluded"
    BUDGET = "budget"
    AGGREGATOR = "aggregator"
    # No domain could be shown to own the board.
    UNPROVEN = "unproven"
    # A register lead's site did not answer, or is a parked page.
    DOMAIN_UNREACHABLE = "domain_unreachable"
    # The posting is no longer listed on its board.
    CLOSED = "closed"
    # The board could not be read, so nothing about the posting is known.
    BOARD_UNREADABLE = "board_unreadable"
    # The company's board lists nothing for the requested roles.
    NO_MATCHING_POSTING = "no_matching_posting"
    # Not proven within the per-candidate time budget.
    PROOF_TIMEOUT = "proof_timeout"


@dataclass(frozen=True)
class DiscoveryRequest:
    roles: tuple[str, ...]
    keywords: tuple[str, ...] = ()
    # The skills each role's search carries, aligned with `roles`; when a
    # caller sends none, the keywords rotate across the searches.
    role_skills: tuple[tuple[str, ...], ...] = ()
    # A city, then optionally its country.
    locations: tuple[str, ...] = ()
    remote: bool = False
    # Asked for explicitly by callers that send work preferences; a request
    # with a place and no preference is treated as onsite.
    onsite: bool = False
    relocation: bool = False
    # Region names a relocation search asks for ("Canada", "Europe").
    relocation_places: tuple[str, ...] = ()
    max_candidates: int = 10
    # Domains the caller already has: skipped, never resolved again.
    exclude_domains: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiscoveryPolicy:
    # Billable Olostep requests per run, retries included.
    max_calls: int = 10
    # Searches spent on queries; the rest of the budget resolves names.
    max_query_searches: int = 4
    # Extra searches of the boards employers outside tech use (Workday,
    # SmartRecruiters, iCIMS, Recruitee), one per role up to this many.
    max_wide_searches: int = 2
    max_hits_per_query: int = 10
    # Olostep requests in flight at once for one run (queries, then names).
    max_concurrent_searches: int = 4
    search_cache_ttl_seconds: int = 6 * 3600
    resolution_cache_ttl_seconds: int = 7 * 24 * 3600
    # Room for the first wave of searches (Olostep cuts them off at 30 s), one
    # retry wave, then proof.
    deadline_seconds: float = 150.0
    # A provider that timed out on a burst often answers once it is over.
    retry_failed_queries: bool = True
    # Candidates read and proven per run: each costs a board scan, and a
    # name search plus site pages when the board does not name its owner.
    max_candidates_to_prove: int = 24
    # A request for more than `deep_above` companies has more proven, up to this.
    deep_above: int = 15
    max_candidates_to_prove_deep: int = 48
    # Name searches are the dearest proof and the least productive (6 of 8
    # calls per profile, most still unproven, 2026-10-31): the free proofs
    # run first, and only this many names are searched per run.
    max_name_searches: int = 4
    max_open_web_name_searches: int = 4
    # Per candidate, from finding its board to proving its domain: past it
    # the candidate is dropped rather than holding the match back. A name
    # search is part of it and took 11-15 s on 2026-11-29, so 12 s dropped
    # candidates whose lookup had succeeded.
    proof_timeout_seconds: float = 30.0
    # Open-web search (no ATS site filter) for onsite requests, read by a
    # model, and the model calls one run may spend on it and on careers
    # pages. Used only when the job is given a model (flag-gated).
    max_open_web_queries: int = 2
    max_llm_calls: int = 6
    # Open-web search runs only when the index, ATS and register searches
    # together found fewer candidates than this.
    open_web_min_found: int = 5


DEFAULT_DISCOVERY_POLICY = DiscoveryPolicy()


@dataclass(frozen=True)
class HitEvidence:
    url: str
    title: str | None
    snippet: str | None
    query_index: int


@dataclass
class Candidate:
    """One company. `domain` and `resolution` are set once it is proven,
    `posting` once its posting has been read from the board."""

    source: CandidateSource
    company_name: str | None
    domain: str | None = None
    resolution: Resolution | None = None
    ats_provider: str | None = None
    ats_token: str | None = None
    ats_region: str | None = None
    # The posting a hit pointed at; None for a board's home page or a
    # company found by name, where the best matching posting is chosen.
    posting_id: str | None = None
    role_titles: list[str] = field(default_factory=list)
    evidence: list[HitEvidence] = field(default_factory=list)
    posting: NormalizedJob | None = None
    # Other open postings on the same board for the requested roles, so the
    # caller can pick one that fits where the person can work.
    alternatives: list[NormalizedJob] = field(default_factory=list)
    proof_url: str | None = None
    # The job as another job site lists it: the board must carry the same one,
    # and it is shown with that site's link (app/discovery/listed_jobs.py).
    listings: list[NormalizedJob] = field(default_factory=list)
    # What the company says about visas and relocation beyond this posting
    # (its other postings, its careers page, its Hacker News hiring posts),
    # read for relocation requests only: offered | not_offered | not_stated.
    company_visa: str = "not_stated"
    company_relocation: str = "not_stated"
    company_evidence_url: str | None = None
    # On the UK register of licensed sponsors, checked only for postings in
    # the UK. A label: the register names organisations, not domains.
    uk_licensed_sponsor: bool | None = None
    # Which search found it: index | ats_search | register | live_jobs (None:
    # open web).
    origin: str | None = None
    # How it was verified: ats_proof | domain_check.
    verified_via: str | None = None

    @property
    def confidence(self) -> str:
        # A reachable site is no proof of an open role, so it is never high.
        if self.resolution is Resolution.DOMAIN_CHECK:
            return "medium"
        return "high" if self.resolution is not None else "medium"


@dataclass
class DiscoveryUsage:
    max_calls: int = 0
    calls: int = 0
    query_searches: int = 0
    resolution_searches: int = 0
    cache_hits: int = 0
    failures: int = 0
    llm_calls: int = 0

    def to_dict(self) -> dict:
        return {
            "provider": "olostep",
            "max_calls": self.max_calls,
            "calls": self.calls,
            "query_searches": self.query_searches,
            "resolution_searches": self.resolution_searches,
            "cache_hits": self.cache_hits,
            "failures": self.failures,
            "llm_calls": self.llm_calls,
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
