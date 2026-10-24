"""Application policy for people collection (PR #8): what one run may
cost, per run (one company), per provider and per host, and the fixed
page-finding constants. Plain frozen dataclasses, not env config - same
precedent as SignalCollectionPolicy (kept parallel, D7). See
docs/people/DESIGN.md sections 6.1 and 13."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from types import MappingProxyType

from app.domain.people import (
    MAX_CHANNELS_PER_PERSON,
    MAX_EXCERPTS_PER_TARGET,
    PeopleProvider,
)
from app.domain.website_discovery import PageType

# The only paths ever probed without having seen a link to them - at most
# three, each robots-checked before it is requested (D8).
PROBE_PATHS: tuple[str, ...] = ("/team", "/about", "/leadership")

# Link classifications worth reading for people.
PEOPLE_PAGE_TYPES: frozenset[PageType] = frozenset(
    {PageType.LEADERSHIP, PageType.TEAM, PageType.PEOPLE, PageType.ABOUT, PageType.COMPANY}
)
# Pages whose own links may be followed one hop.
ONE_HOP_PAGE_TYPES: frozenset[PageType] = frozenset({PageType.ABOUT, PageType.COMPANY})


def _positive(name: str, value: float, *, allow_zero: bool = False) -> None:
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{name} must be {'non-negative' if allow_zero else 'positive'}")


@dataclass(frozen=True)
class PeopleFetchPolicy:
    """Per-response limits. Satisfies app/net/fetcher.py's FetchPolicy
    structurally (the provider, Stage 4, passes it to SafeFetcher)."""

    max_redirects: int = 3
    max_response_bytes: int = 2 * 1024 * 1024
    max_decompressed_bytes: int = 8 * 1024 * 1024
    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 10.0
    write_timeout_seconds: float = 5.0
    pool_timeout_seconds: float = 5.0
    max_retries: int = 2

    def __post_init__(self) -> None:
        _positive("max_redirects", self.max_redirects, allow_zero=True)
        _positive("max_retries", self.max_retries, allow_zero=True)
        _positive("max_response_bytes", self.max_response_bytes)
        if self.max_decompressed_bytes < self.max_response_bytes:
            raise ValueError("max_decompressed_bytes must be >= max_response_bytes")
        for name in (
            "connect_timeout_seconds",
            "read_timeout_seconds",
            "write_timeout_seconds",
            "pool_timeout_seconds",
        ):
            _positive(name, getattr(self, name))


@dataclass(frozen=True)
class PeopleProviderLimits:
    max_requests: int = 20
    max_requests_per_host: int = 20
    deadline_seconds: float = 50.0
    max_probes: int = len(PROBE_PATHS)
    max_people_pages: int = 6
    max_one_hop_pages: int = 1
    max_candidates_per_page: int = 150
    max_people_per_run: int = 100
    max_channels_per_person: int = MAX_CHANNELS_PER_PERSON
    max_excerpts_per_target: int = MAX_EXCERPTS_PER_TARGET
    min_recollect_interval: timedelta = timedelta(days=7)
    lease_duration: timedelta = timedelta(minutes=3)
    fetch: PeopleFetchPolicy = field(default_factory=PeopleFetchPolicy)

    def __post_init__(self) -> None:
        for name in (
            "max_requests",
            "max_requests_per_host",
            "deadline_seconds",
            "max_people_pages",
            "max_candidates_per_page",
            "max_people_per_run",
        ):
            _positive(name, getattr(self, name))
        _positive("max_probes", self.max_probes, allow_zero=True)
        _positive("max_one_hop_pages", self.max_one_hop_pages, allow_zero=True)
        if self.max_probes > len(PROBE_PATHS):
            raise ValueError("at most the fixed probe paths may be probed")
        if self.max_requests_per_host > self.max_requests:
            raise ValueError("max_requests_per_host must not exceed max_requests")
        if self.first_attempts > self.max_requests:
            raise ValueError("the planned first attempts must fit inside max_requests")
        if not 1 <= self.max_channels_per_person <= MAX_CHANNELS_PER_PERSON:
            raise ValueError("max_channels_per_person out of range")
        if not 1 <= self.max_excerpts_per_target <= MAX_EXCERPTS_PER_TARGET:
            raise ValueError("max_excerpts_per_target out of range")
        if self.lease_duration.total_seconds() <= self.deadline_seconds:
            raise ValueError("lease_duration must exceed the provider deadline")
        if self.min_recollect_interval <= timedelta(0):
            raise ValueError("min_recollect_interval must be positive")

    @property
    def first_attempts(self) -> int:
        """Homepage + robots.txt + probes + people pages + one-hop pages.
        What remains of max_requests absorbs retries and redirect hops,
        which SafeFetcher charges as requests too."""
        return 2 + self.max_probes + self.max_people_pages + self.max_one_hop_pages


FIRST_PARTY_LIMITS = PeopleProviderLimits()


@dataclass(frozen=True)
class PeopleCollectionPolicy:
    max_total_requests: int = 20
    overall_timeout_seconds: float = 60.0
    stored_discovery_max_age: timedelta = timedelta(days=7)
    providers: Mapping[PeopleProvider, PeopleProviderLimits] = field(
        default_factory=lambda: MappingProxyType({PeopleProvider.FIRST_PARTY: FIRST_PARTY_LIMITS})
    )

    def __post_init__(self) -> None:
        _positive("max_total_requests", self.max_total_requests)
        _positive("overall_timeout_seconds", self.overall_timeout_seconds)
        if self.stored_discovery_max_age <= timedelta(0):
            raise ValueError("stored_discovery_max_age must be positive")
        if set(self.providers) != set(PeopleProvider):
            raise ValueError("every provider needs limits")
        for limits in self.providers.values():
            if limits.max_requests > self.max_total_requests:
                raise ValueError("a provider cannot exceed the run's request ceiling")
            if limits.deadline_seconds > self.overall_timeout_seconds:
                raise ValueError("a provider deadline cannot exceed the run's")

    def limits_for(self, provider: PeopleProvider) -> PeopleProviderLimits:
        return self.providers[provider]


DEFAULT_PEOPLE_POLICY = PeopleCollectionPolicy()
