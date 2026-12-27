"""Application policy for company-signal collection: what one run
may cost, per run (one company), per provider and per host. Plain frozen
dataclasses, not env config - same precedent as DiscoveryPolicy,
CrawlPolicy and JobBoardPolicy. Feature flags (on/off) are operational
config and live in app/core/settings.py when Stage 5 adds them; the
numbers here are not tunable per environment.

Also holds the rate-gate decision (decide_rate_gate). Stage 4 runs it
atomically inside Redis as a Lua script; keeping the arithmetic here, pure,
means the script has a tested specification to match."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from types import MappingProxyType

from app.domain.signals import COMPANY_RUN_PROVIDERS, SignalFailureCode, SignalProvider
from app.domain.website_discovery import DiscoveryPolicy, PageType


def _require_positive(name: str, value: int, *, allow_zero: bool = False) -> None:
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{name} must be {'non-negative' if allow_zero else 'positive'}")


def _ms(value: timedelta) -> int:
    return int(value.total_seconds() * 1000)


# The reduced discovery a signal run does for itself only when neither its
# own source registry nor a recent research run's stored discovery can
# supply newsroom/feed URLs. WebsiteDiscoveryService is called, never
# modified, so it meters itself with its own DiscoveryBudget; the first-party
# provider reserves this policy's max_total_requests from the signal budget
# before calling it and settles on the count discovery reports
# (ScopedSignalBudget.reserve). Those requests are therefore inside the run
# budget, not on top of it.
SIGNAL_DISCOVERY_POLICY = DiscoveryPolicy(
    max_total_requests=12,
    max_sitemaps=3,
    max_sitemap_depth=1,
    max_urls_examined=2000,
    max_candidates=1000,
    overall_timeout_seconds=20.0,
)

# Discovered page types worth reading for signals. HOME is included because
# feed <link rel="alternate"> tags usually live there.
SIGNAL_SOURCE_PAGE_TYPES: frozenset[PageType] = frozenset(
    {PageType.HOME, PageType.NEWS, PageType.PRESS, PageType.BLOG}
)


@dataclass(frozen=True)
class SignalFetchPolicy:
    """Per-response limits. Satisfies app/net/fetcher.py's FetchPolicy
    structurally. Smaller than the crawl's: a feed or an article page has
    no business being megabytes of HTML."""

    max_redirects: int = 3
    max_response_bytes: int = 2 * 1024 * 1024
    max_decompressed_bytes: int = 8 * 1024 * 1024
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0
    write_timeout_seconds: float = 5.0
    pool_timeout_seconds: float = 5.0
    # SafeFetcher's immediate retries (502/503/504, network errors). A paced
    # provider uses 0 and retries through its rate gate instead.
    max_retries: int = 2

    def __post_init__(self) -> None:
        _require_positive("max_redirects", self.max_redirects, allow_zero=True)
        _require_positive("max_retries", self.max_retries, allow_zero=True)
        _require_positive("max_response_bytes", self.max_response_bytes)
        if self.max_decompressed_bytes < self.max_response_bytes:
            raise ValueError("max_decompressed_bytes must be >= max_response_bytes")


@dataclass(frozen=True)
class RateGatePolicy:
    """Cross-worker pacing for one provider."""

    # One request per this interval, across every worker.
    min_interval: timedelta
    # A caller that would have to wait longer than this is denied instead of
    # queueing, so a burst of workers fails fast.
    max_wait: timedelta
    # After the provider answers 429, every worker stops for this long.
    cooldown_after_rate_limited: timedelta
    # At most this many requests in any rolling minute; 0 = no such limit.
    # Lets a burst go out at min_interval while staying under a per-minute plan.
    max_per_minute: int = 0

    def __post_init__(self) -> None:
        _require_positive("max_per_minute", self.max_per_minute, allow_zero=True)
        if self.min_interval <= timedelta(0):
            raise ValueError("min_interval must be positive")
        if self.max_wait < timedelta(0):
            raise ValueError("max_wait must not be negative")
        if self.cooldown_after_rate_limited <= timedelta(0):
            raise ValueError("cooldown_after_rate_limited must be positive")


@dataclass(frozen=True)
class ProviderLimits:
    max_requests: int
    max_requests_per_host: int
    deadline_seconds: float
    # Feeds/newsroom pages for first-party; queries for an index provider.
    max_sources: int
    max_items_per_source: int
    max_items: int
    # Article pages fetched to read dates, evidence or revisions. Zero for a
    # provider that must never fetch the articles it lists.
    max_item_fetches: int
    # Items published (or, failing that, seen) before this are skipped.
    lookback: timedelta
    # A usable collection newer than this means the provider is skipped.
    min_recollect_interval: timedelta
    # How long a (domain, provider) collection lease lasts; must outlive
    # the provider's deadline so a live run never loses its own lease.
    lease_duration: timedelta
    # Successive runs of a gated provider pass through the shared rate gate.
    rate_gate: RateGatePolicy | None = None
    # Per-response limits for this provider; None means the collection's.
    fetch: SignalFetchPolicy | None = None

    def __post_init__(self) -> None:
        for name in ("max_requests", "max_sources", "max_items_per_source", "max_items"):
            _require_positive(name, getattr(self, name))
        _require_positive("max_item_fetches", self.max_item_fetches, allow_zero=True)
        if not 0 < self.max_requests_per_host <= self.max_requests:
            raise ValueError("max_requests_per_host must be in 1..max_requests")
        if self.deadline_seconds <= 0:
            raise ValueError("deadline_seconds must be positive")
        if self.lookback <= timedelta(0) or self.min_recollect_interval < timedelta(0):
            raise ValueError("lookback must be positive and min_recollect_interval >= 0")
        if self.lease_duration <= timedelta(seconds=self.deadline_seconds):
            raise ValueError("lease_duration must exceed the provider deadline")
        # A gated provider's every request must pass the gate: no hidden
        # retries and no redirect hops inside one fetch.
        if self.rate_gate is not None and (
            self.fetch is None or self.fetch.max_retries or self.fetch.max_redirects
        ):
            raise ValueError(
                "a rate-gated provider needs a fetch policy without retries or redirects"
            )


FIRST_PARTY_LIMITS = ProviderLimits(
    # 12 for a discovery fallback (only when no known or stored sources) plus
    # 25 for robots.txt, feeds, newsroom pages and article fetches.
    max_requests=37,
    max_requests_per_host=37,  # every first-party request is on the company's own site
    deadline_seconds=60.0,  # 20 s discovery fallback + 40 s collection
    max_sources=4,
    max_items_per_source=50,
    max_items=100,
    max_item_fetches=12,
    lookback=timedelta(days=365),
    min_recollect_interval=timedelta(hours=24),
    lease_duration=timedelta(minutes=5),
)

GDELT_LIMITS = ProviderLimits(
    max_requests=2,
    max_requests_per_host=2,
    deadline_seconds=20.0,
    max_sources=1,  # one query per domain
    max_items_per_source=75,  # GDELT's default record count
    max_items=75,
    max_item_fetches=0,  # third-party articles are never fetched
    lookback=timedelta(days=90),  # GDELT DOC 2.0 searches a rolling 3-month window
    min_recollect_interval=timedelta(hours=24),
    lease_duration=timedelta(minutes=5),
    rate_gate=RateGatePolicy(
        # The documented limit is unknown; one secondhand source says one
        # request per 5 s. Pace slower than that until validated.
        min_interval=timedelta(seconds=6),
        max_wait=timedelta(seconds=15),
        cooldown_after_rate_limited=timedelta(minutes=15),
    ),
    fetch=SignalFetchPolicy(
        # Every request goes through the gate: no redirect hops, no hidden
        # retries. 75 artlist records are a few tens of KB.
        max_redirects=0,
        max_retries=0,
        max_response_bytes=1024 * 1024,
        max_decompressed_bytes=4 * 1024 * 1024,
    ),
)


def _default_provider_limits() -> Mapping[SignalProvider, ProviderLimits]:
    return MappingProxyType(
        {SignalProvider.FIRST_PARTY: FIRST_PARTY_LIMITS, SignalProvider.GDELT: GDELT_LIMITS}
    )


@dataclass(frozen=True)
class SignalCollectionPolicy:
    """Limits for one signal run, i.e. one company. max_total_requests is
    the hard ceiling on every network request the run makes - discovery
    fallback (reserved), robots.txt, feeds, pages, GDELT, retries and
    redirect hops (SafeFetcher charges each attempt and each hop). There is
    no request outside it."""

    max_total_requests: int = 40
    overall_timeout_seconds: float = 75.0
    max_concurrent_providers: int = 2
    # A stored research-run discovery older than this is not reused.
    discovery_reuse_max_age: timedelta = timedelta(days=7)
    discovery_fallback: DiscoveryPolicy = SIGNAL_DISCOVERY_POLICY
    # The reduced discovery does not honour robots Disallow or pin the site,
    # so the job runs with it off unless
    # SIGNAL_DISCOVERY_FALLBACK_ENABLED says otherwise. Off: with no registry
    # and no recent research discovery, only the homepage (and the feeds it
    # links) is read.
    discovery_fallback_enabled: bool = True
    fetch: SignalFetchPolicy = field(default_factory=SignalFetchPolicy)
    providers: Mapping[SignalProvider, ProviderLimits] = field(
        default_factory=_default_provider_limits
    )

    def __post_init__(self) -> None:
        _require_positive("max_total_requests", self.max_total_requests)
        _require_positive("max_concurrent_providers", self.max_concurrent_providers)
        if self.overall_timeout_seconds <= 0:
            raise ValueError("overall_timeout_seconds must be positive")
        missing = COMPANY_RUN_PROVIDERS - set(self.providers)
        if missing:
            raise ValueError(f"no limits for providers: {sorted(p.value for p in missing)}")
        others = set(self.providers) - COMPANY_RUN_PROVIDERS
        if others:
            raise ValueError(f"not collected by a company run: {sorted(p.value for p in others)}")
        for provider, limits in self.providers.items():
            if limits.max_requests > self.max_total_requests:
                raise ValueError(f"{provider.value} may not exceed the run's request limit")
            if limits.deadline_seconds > self.overall_timeout_seconds:
                raise ValueError(f"{provider.value} may not outlive the run's deadline")
        first_party = self.providers[SignalProvider.FIRST_PARTY]
        fallback = self.discovery_fallback
        if fallback.max_total_requests >= first_party.max_requests_per_host:
            raise ValueError("the discovery fallback must leave first-party requests to collect")
        if fallback.overall_timeout_seconds >= first_party.deadline_seconds:
            raise ValueError("the discovery fallback must finish inside the first-party deadline")

    def limits_for(self, provider: SignalProvider) -> ProviderLimits:
        return self.providers[provider]


DEFAULT_SIGNAL_POLICY = SignalCollectionPolicy()


@dataclass(frozen=True)
class HnIntakePolicy:
    """Limits for one intake run of the Hacker News hiring thread.

    Not a company run, so not part of SignalCollectionPolicy.
    """

    # The user lookup, a few candidate threads, the thread itself and up to
    # max_posts_per_run posts, with room for SafeFetcher's retries.
    max_requests: int = 450
    deadline_seconds: float = 300.0
    # whoishiring posts three stories a month (hiring, wants to be hired,
    # freelancer): six candidates reach back across one month boundary.
    max_thread_candidates: int = 6
    # A thread has had 230-320 top-level comments; ids past this wait for
    # the next poll.
    max_posts_per_run: int = 350
    concurrency: int = 4
    # The schedule, from when the thread was posted: most posts arrive in the
    # first days (58-72% on day 1), the rest trickle in, and the thread takes
    # no new comments after 14 days.
    early_period: timedelta = timedelta(days=3)
    early_interval: timedelta = timedelta(hours=3)
    late_interval: timedelta = timedelta(days=1)
    close_after: timedelta = timedelta(days=14)
    # A poll counts from when the last one started; this much early is still
    # on time, so a slow run does not push the next one a whole interval.
    poll_tolerance: timedelta = timedelta(minutes=15)
    # Matching a first poll's posts: about two requests per post.
    match_max_requests: int = 1000
    match_deadline_seconds: float = 480.0
    record_concurrency: int = 4
    fetch: SignalFetchPolicy = field(
        default_factory=lambda: SignalFetchPolicy(
            # The API answers directly; a redirect would be a change worth
            # failing on, not following. Items are a few KB.
            max_redirects=0,
            max_response_bytes=256 * 1024,
            max_decompressed_bytes=1024 * 1024,
        )
    )

    def __post_init__(self) -> None:
        for name in (
            "max_requests",
            "max_thread_candidates",
            "max_posts_per_run",
            "concurrency",
            "match_max_requests",
            "record_concurrency",
        ):
            _require_positive(name, getattr(self, name))
        if self.deadline_seconds <= 0 or self.match_deadline_seconds <= 0:
            raise ValueError("deadlines must be positive")
        if not timedelta(0) < self.early_period < self.close_after:
            raise ValueError("the early period must end before the thread closes")
        if not timedelta(0) <= self.poll_tolerance < self.early_interval <= self.late_interval:
            raise ValueError("intervals must grow and outlast the tolerance")
        if self.max_posts_per_run + self.max_thread_candidates + 2 > self.max_requests:
            raise ValueError("max_requests must cover a full run")


DEFAULT_HN_POLICY = HnIntakePolicy()


@dataclass(frozen=True)
class IdentityMatchPolicy:
    """Limits for matching one mention to a company site.

    Requests are charged to the caller's budget.
    """

    # The item's links are tried in order; past the first two they are
    # mostly docs, repos and socials, never worth a request each.
    max_candidates: int = 2
    # robots.txt and the homepage are small; a homepage that is not is
    # still read only for its name.
    fetch: SignalFetchPolicy = field(default_factory=SignalFetchPolicy)

    def __post_init__(self) -> None:
        _require_positive("max_candidates", self.max_candidates)


DEFAULT_IDENTITY_MATCH_POLICY = IdentityMatchPolicy()


# --- rate gate ---------------------------------------------------------------

# The rolling window RateGatePolicy.max_per_minute counts over.
RATE_GATE_WINDOW_MS = 60_000


@dataclass(frozen=True)
class RateGateDecision:
    allowed: bool
    # How long the caller must sleep before sending (0 when denied).
    wait_ms: int
    # The gate state to store when allowed; None when denied (state unchanged).
    next_free_ms: int | None
    denial: SignalFailureCode | None = None


def decide_rate_gate(
    *,
    now_ms: int,
    next_free_ms: int | None,
    cooldown_until_ms: int | None,
    policy: RateGatePolicy,
    recent_slots_ms: Sequence[int] = (),
) -> RateGateDecision:
    """Reserve the next request slot, or deny. All times are the gate's own
    clock (Redis TIME in Stage 4, so every worker shares one clock). A slot's
    spacing once reserved is never released - a cancelled caller wastes it,
    which only slows the next one, whereas releasing could let two through
    together. (The Redis gate does give back a cancelled caller's place in
    the minute budget, since that call never went out.)

    `recent_slots_ms` are the slots already reserved, oldest first. Slots are
    handed out in time order, so a minute budget of N is met by starting no
    earlier than a minute after the Nth most recent slot."""
    if cooldown_until_ms is not None and now_ms < cooldown_until_ms:
        return RateGateDecision(
            allowed=False, wait_ms=0, next_free_ms=None, denial=SignalFailureCode.RATE_LIMITED
        )
    slot = max(now_ms, next_free_ms if next_free_ms is not None else now_ms)
    budget = policy.max_per_minute
    if budget and len(recent_slots_ms) >= budget:
        slot = max(slot, recent_slots_ms[-budget] + RATE_GATE_WINDOW_MS)
    wait = slot - now_ms
    if wait > _ms(policy.max_wait):
        return RateGateDecision(
            allowed=False, wait_ms=0, next_free_ms=None, denial=SignalFailureCode.RATE_LIMITED
        )
    return RateGateDecision(
        allowed=True, wait_ms=wait, next_free_ms=slot + _ms(policy.min_interval)
    )


def cooldown_until(now_ms: int, policy: RateGatePolicy) -> int:
    """The cooldown deadline to store after the provider answers 429."""
    return now_ms + _ms(policy.cooldown_after_rate_limited)
