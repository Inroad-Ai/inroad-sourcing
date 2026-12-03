"""Pure domain types for ATS job-board ingestion (PR #6). No SQLAlchemy, no
httpx, no Pydantic - same contract as app/domain/website_discovery.py, so
adapters, the orchestrator and persistence can all share these types
without dragging in each other's concerns.

Vocabulary:
- a *board* is one provider-hosted job listing (e.g. Greenhouse board
  "acme"). It is the stable parent of a set of jobs - there is deliberately
  no company entity.
- a *scan* is one attempt to read a board's whole listing. Its outcome says
  how far that listing can be trusted, which is what decides whether the
  absence of a job may ever be read as "closed" (see lifecycle below)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol

JOBS_SCHEMA_VERSION = 1

GLOBAL_REGION = "global"
EU_REGION = "eu"


class JobProvider(StrEnum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    SMARTRECRUITERS = "smartrecruiters"
    WORKABLE = "workable"
    RECRUITEE = "recruitee"
    WORKDAY = "workday"
    ICIMS = "icims"


class BoardDiscoverySource(StrEnum):
    """How a board reference was found. Ordered by trust: a link on a
    careers/jobs page is a stronger claim of ownership than a link
    anywhere else on the company's own site."""

    CAREERS_PAGE_LINK = "careers_page_link"
    SITE_LINK = "site_link"
    # The board's own page names the company's site (Ashby's public website,
    # Lever's header logo link): the ATS account owner's own claim.
    BOARD_SITE_LINK = "board_site_link"
    # A posting on the board links the site, whose name matches the board's
    # company. The weakest: postings also link partners and products.
    POSTING_LINK = "posting_link"

    @property
    def rank(self) -> int:
        return _SOURCE_RANK[self]


_SOURCE_RANK = {
    BoardDiscoverySource.CAREERS_PAGE_LINK: 4,
    BoardDiscoverySource.BOARD_SITE_LINK: 3,
    BoardDiscoverySource.SITE_LINK: 2,
    BoardDiscoverySource.POSTING_LINK: 1,
}


def board_key(provider: JobProvider, token: str) -> str:
    """The identity form of a board token. Deliberately the identity
    function: whether each provider treats tokens case-insensitively is
    unverified, and folding case early could merge two different
    companies' boards. If a provider is later verified case-insensitive,
    change this in one place together with a migration that merges the
    resulting duplicate boards."""
    return token


@dataclass(frozen=True)
class BoardRef:
    provider: JobProvider
    token: str  # exactly as discovered; the value used in requests
    region: str = GLOBAL_REGION

    @property
    def key(self) -> str:
        return board_key(self.provider, self.token)


@dataclass(frozen=True)
class DiscoveredBoard:
    ref: BoardRef
    source: BoardDiscoverySource
    # Page the strongest link was found on. Untrusted data: stored for
    # audit, never fetched.
    discovered_from_url: str | None = None


def board_priority_key(board: DiscoveredBoard) -> tuple[int, str, str, str]:
    """Total, deterministic order for choosing among boards: strongest
    discovery source first, then provider/region/token."""
    return (-board.source.rank, board.ref.provider.value, board.ref.region, board.ref.token)


class WorkplaceType(StrEnum):
    ONSITE = "onsite"
    REMOTE = "remote"
    HYBRID = "hybrid"
    UNSPECIFIED = "unspecified"


class EmploymentType(StrEnum):
    FULL_TIME = "full_time"
    PART_TIME = "part_time"
    CONTRACT = "contract"
    INTERN = "intern"
    TEMPORARY = "temporary"


@dataclass(frozen=True)
class NormalizedJob:
    """The product contract for one job. Provider payloads never leave the
    adapter that parsed them. Everything beyond the three required fields
    is optional - "unknown" is represented as None/empty, never invented."""

    external_id: str
    title: str
    source_url: str  # inert data; this service never fetches it
    content_hash: str
    locations: tuple[str, ...] = ()
    workplace_type: WorkplaceType | None = None
    department: str | None = None
    employment_type: EmploymentType | None = None
    posted_at: datetime | None = None
    provider_updated_at: datetime | None = None
    # None means the provider has no description for this job - a real
    # removal, which clears any stored one. It is NOT the same as
    # `description_skipped`.
    description_text: str | None = None
    # The provider did send a description, but this scan's HTML parsing
    # budget ran out before it could be read. Its content is unknown, so a
    # stored description must be kept (see app.db.job_ingest). Not part of
    # content_hash and never persisted.
    description_skipped: bool = False
    # ISO 3166-1 alpha-2: the provider's own country field, else the country
    # a location names. None when nothing names one.
    country: str | None = None
    # Absolute links in the description HTML. Inert data, never fetched;
    # domain proof reads their hosts. Not hashed, not persisted.
    links: tuple[str, ...] = ()
    # For providers whose listing lacks fields only a per-job detail read
    # gives (Workday, iCIMS): this scan did not read this job's detail, so
    # DETAIL_COLUMNS it left empty are unknown, not absent - a stored value
    # is kept (see app.db.job_ingest). Not hashed, not persisted.
    detail_skipped: bool = False


# Columns a per-job detail read fills. When `detail_skipped`, each keeps its
# stored value unless this scan supplied one.
DETAIL_COLUMNS = ("description_text", "posted_at", "employment_type", "workplace_type", "country")


class ScanOutcome(StrEnum):
    COMPLETE = "complete"  # the whole visible listing was received and accounted for
    INCOMPLETE = "incomplete"  # usable data, but completeness is unproven
    FAILED = "failed"  # no usable listing


class ScanReason(StrEnum):
    """Why a scan was not COMPLETE. Also the public, generic error code for
    a FAILED scan - never a raw exception string."""

    # FAILED
    BOARD_NOT_FOUND = "board_not_found"
    RATE_LIMITED = "rate_limited"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    UNEXPECTED_STATUS = "unexpected_status"
    MALFORMED_RESPONSE = "malformed_response"
    RESPONSE_TOO_LARGE = "response_too_large"
    UNSAFE_URL = "unsafe_url"
    REDIRECT_REJECTED = "redirect_rejected"
    TIMEOUT = "timeout"
    NETWORK_ERROR = "network_error"
    BUDGET_EXHAUSTED = "budget_exhausted"
    UNEXPECTED_ERROR = "unexpected_error"
    # INCOMPLETE
    MISSING_IDENTIFIER = "missing_identifier"
    DUPLICATE_IDENTIFIER = "duplicate_identifier"
    SCHEMA_DRIFT = "schema_drift"
    JOBS_CAP_REACHED = "jobs_cap_reached"
    PAGE_LIMIT_REACHED = "page_limit_reached"
    TOTAL_MISMATCH = "total_mismatch"
    UNVERIFIED_PROVIDER_BEHAVIOR = "unverified_provider_behavior"
    EMPTY_LISTING_UNVERIFIED = "empty_listing_unverified"


@dataclass
class ScanStats:
    requests_made: int = 0
    pages_fetched: int = 0
    entries_seen: int = 0
    jobs_normalized: int = 0
    dropped_malformed: int = 0
    # Descriptions dropped because the scan's HTML-parsing budget ran out
    # (the jobs themselves are still ingested).
    descriptions_skipped: int = 0
    # Per-job detail reads (Workday, iCIMS): made, and of those failed or
    # unreadable (the job is still ingested from its listing entry).
    details_read: int = 0
    details_failed: int = 0


@dataclass(frozen=True)
class BoardScan:
    ref: BoardRef
    # When the scan began (taken before its first request). The only time
    # used to order scans against each other - see the lifecycle rules in
    # app/db/job_ingest.py.
    observed_at: datetime
    outcome: ScanOutcome
    reason: ScanReason | None = None
    jobs: list[NormalizedJob] = field(default_factory=list)
    # Every identifier the listing contained, including entries that
    # failed normalization: an entry we can identify but not parse is still
    # evidence the job exists, so it must never be treated as absent.
    seen_external_ids: frozenset[str] = frozenset()
    stats: ScanStats = field(default_factory=ScanStats)
    completed_at: datetime | None = None

    @classmethod
    def failed(
        cls,
        ref: BoardRef,
        observed_at: datetime,
        reason: ScanReason,
        stats: ScanStats | None = None,
    ) -> BoardScan:
        return cls(
            ref=ref,
            observed_at=observed_at,
            outcome=ScanOutcome.FAILED,
            reason=reason,
            stats=stats or ScanStats(),
        )


@dataclass(frozen=True)
class JobBoardPolicy:
    """Conservative limits for one job-ingestion stage. Application policy,
    not env config - same precedent as DiscoveryPolicy/CrawlPolicy. Also
    satisfies SafeFetcher's FetchPolicy protocol structurally."""

    max_boards: int = 3
    max_pages_per_board: int = 20
    page_size: int = 100
    max_total_requests: int = 45
    max_jobs_per_board: int = 2000
    max_concurrent_boards: int = 2
    max_redirects: int = 3
    # Memory, not just bandwidth, is what these bound: json.loads inflates a
    # body by ~2x for text-heavy payloads and measured ~9x for payloads of
    # many tiny objects. At the 12 MiB cap a hostile board costs ~110 MiB
    # while it is parsed, and max_concurrent_boards of them are in flight
    # at once, so the worst case stays near 220 MiB (the earlier 30 MiB cap
    # allowed ~540 MiB). The cost is that a board whose listing exceeds
    # 12 MiB of JSON fails closed (`response_too_large`) rather than being
    # partially read - safe, and such a board needs a streaming parser or
    # pagination, not a bigger buffer. The compressed cap sits below the
    # decompressed one so a plain response cannot exceed either.
    max_response_bytes: int = 8 * 1024 * 1024
    max_decompressed_bytes: int = 12 * 1024 * 1024
    # Total HTML characters one scan may feed the description parser (see
    # app.ats.normalize.TextBudget): at ~14 MB/s that is well under a
    # second of event-loop time for realistic HTML.
    max_html_chars_per_scan: int = 5_000_000
    # Per-job detail reads, for providers whose listing has no description
    # (Workday, iCIMS). A separate allowance from max_total_requests, so they
    # can never starve another board's listing; they also stop once less
    # than detail_min_remaining_seconds of the stage deadline is left. Jobs
    # whose description is already stored are never re-read.
    max_detail_reads_per_board: int = 20
    max_total_detail_requests: int = 30
    detail_concurrency: int = 4
    detail_min_remaining_seconds: float = 15.0
    overall_timeout_seconds: float = 60.0
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0
    write_timeout_seconds: float = 5.0
    pool_timeout_seconds: float = 5.0
    # Entries that carry an id but fail field normalization are tolerated
    # up to max(floor, ratio * entries); beyond that the provider's format
    # has probably changed and the scan cannot be trusted.
    max_dropped_malformed_floor: int = 5
    max_dropped_malformed_ratio: float = 0.10


DEFAULT_JOB_BOARD_POLICY = JobBoardPolicy()


@dataclass(frozen=True)
class LifecyclePolicy:
    """When absence may be read as closure."""

    # Complete scans closer together than this still refresh presence but
    # do not count as an absence observation, so several quick runs cannot
    # close a job off one provider glitch.
    absence_spacing: timedelta = timedelta(hours=1)
    close_after_missed_scans: int = 2
    # observed_at further in the future than this (relative to the DB
    # clock) is clamped, so one badly skewed worker clock cannot freeze
    # absence processing for a board.
    max_clock_skew: timedelta = timedelta(seconds=60)


DEFAULT_LIFECYCLE_POLICY = LifecyclePolicy()


@dataclass(frozen=True)
class PersistencePolicy:
    """How long one board's ingestion transaction may wait on the database.
    Applied with SET LOCAL semantics, so it covers that transaction only and
    never leaks to the pooled connection's next user.

    lock_timeout bounds waiting for another scan of the SAME board (the only
    lock these transactions contend on). A healthy holder finishes within
    seconds - its work is at most ~2,000 job rows - so 10 s only trips on a
    stuck or very slow holder, and failing is cheap: nothing was written, and
    the next run rescans the board.

    statement_timeout bounds each statement. The largest is a 500-row upsert
    (a few MB of text); 30 s is far above that and well below the job's own
    time limits, so a wedged statement cannot hold the board lock forever."""

    lock_timeout: timedelta = timedelta(seconds=10)
    statement_timeout: timedelta = timedelta(seconds=30)


DEFAULT_PERSISTENCE_POLICY = PersistencePolicy()


class PersistErrorCode(StrEnum):
    """Why persisting a board failed - a closed, generic vocabulary. Never
    carries database text, which can echo scraped job content."""

    LOCK_TIMEOUT = "lock_timeout"
    STATEMENT_TIMEOUT = "statement_timeout"
    DEADLOCK = "deadlock"
    POOL_TIMEOUT = "pool_timeout"
    CONNECTION_ERROR = "connection_error"
    DATABASE_ERROR = "database_error"
    UNEXPECTED_ERROR = "unexpected_error"


class ApplyStatus(StrEnum):
    APPLIED = "applied"
    ALREADY_APPLIED = "already_applied"  # same (run, board) delivered twice
    NOT_RECORDED = "not_recorded"  # e.g. board_not_found: nothing worth persisting
    PERSIST_FAILED = "persist_failed"
    # The research worker no longer holds its run's claim; nothing was written.
    CLAIM_LOST = "claim_lost"


@dataclass(frozen=True)
class ApplyReport:
    status: ApplyStatus
    jobs_upserted: int = 0
    jobs_closed: int = 0
    absence_counted: bool = False
    # Set only with PERSIST_FAILED.
    error_code: PersistErrorCode | None = None


class DescribedJobs(Protocol):
    """External ids on a board that already have a stored description, so a
    scan does not read their detail again. Implemented by the job layer.
    Must not raise: on any failure it answers empty (read as usual)."""

    async def described(self, ref: BoardRef) -> frozenset[str]: ...


class JobScanSink(Protocol):
    """Where finished scans go. Implemented by the job layer so the research
    service stays free of Postgres. Must not raise (other than
    cancellation): a persistence failure is reported, not propagated."""

    async def accept(self, board: DiscoveredBoard, scan: BoardScan) -> ApplyReport: ...


class JobIngestionStatus(StrEnum):
    OK = "ok"  # every board scanned COMPLETE and persisted
    PARTIAL = "partial"
    FAILED = "failed"  # nothing usable was scanned and persisted
    NO_BOARDS = "no_boards"


@dataclass(frozen=True)
class BoardReport:
    provider: JobProvider
    region: str
    token: str
    outcome: ScanOutcome
    reason: ScanReason | None
    persistence: ApplyStatus
    persistence_error: PersistErrorCode | None = None
    entries_seen: int = 0
    jobs_normalized: int = 0
    dropped_malformed: int = 0
    requests_made: int = 0
    jobs_closed: int = 0
    absence_counted: bool = False


@dataclass(frozen=True)
class JobIngestionResult:
    status: JobIngestionStatus
    boards: list[BoardReport]
    boards_skipped: int = 0
    schema_version: int = JOBS_SCHEMA_VERSION
