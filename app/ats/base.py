"""Shared machinery for provider adapters (template method). A concrete
adapter says *how to read its provider* - which hosts it may talk to, how
to collect the raw listing, how to identify and normalize one entry. This
base owns everything common: fetching through SafeFetcher, mapping HTTP and
transport failures to scan reasons, JSON parsing, entry accounting, and the
completeness verdict.

Adapters never open sockets or import an HTTP client: all traffic goes
through the SafeFetcher they are handed, restricted to the adapter's own
fixed API hosts, and no URL taken from provider data is ever requested."""

from __future__ import annotations

import asyncio
import contextlib
import json
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from app.ats.capabilities import CAPABILITIES, ProviderCapabilities
from app.ats.completeness import ListingFacts, classify_scan
from app.ats.normalize import TextBudget
from app.domain.budget import JobBoardBudget, JobBoardBudgetExceededError
from app.domain.job_board import (
    BoardRef,
    BoardScan,
    JobBoardPolicy,
    JobProvider,
    NormalizedJob,
    ScanReason,
    ScanStats,
)
from app.domain.website_discovery import DiscoveryFailureReason
from app.net.fetcher import FetchError, SafeFetcher

_JSON_CONTENT_TYPES = ("application/json",)
_HTML_CONTENT_TYPES = ("text/html",)

_FETCH_FAILURE_TO_REASON: dict[DiscoveryFailureReason, ScanReason] = {
    DiscoveryFailureReason.UNSAFE_URL: ScanReason.UNSAFE_URL,
    DiscoveryFailureReason.REDIRECT_REJECTED: ScanReason.REDIRECT_REJECTED,
    DiscoveryFailureReason.TOO_MANY_REDIRECTS: ScanReason.REDIRECT_REJECTED,
    DiscoveryFailureReason.RESPONSE_TOO_LARGE: ScanReason.RESPONSE_TOO_LARGE,
    DiscoveryFailureReason.UNSUPPORTED_CONTENT: ScanReason.MALFORMED_RESPONSE,
    DiscoveryFailureReason.CONNECT_TIMEOUT: ScanReason.TIMEOUT,
    DiscoveryFailureReason.READ_TIMEOUT: ScanReason.TIMEOUT,
    DiscoveryFailureReason.DISCOVERY_BUDGET_EXHAUSTED: ScanReason.BUDGET_EXHAUSTED,
}


class ScanAbort(Exception):
    """A listing request failed. On the first request that means the whole
    scan FAILED; on a later page it means the scan is INCOMPLETE."""

    def __init__(self, reason: ScanReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


class MalformedEntry(Exception):
    """One identified entry could not be normalized."""


@dataclass
class ScanContext:
    fetcher: SafeFetcher
    budget: JobBoardBudget
    policy: JobBoardPolicy
    # Ids on this board whose description is already stored: their detail
    # is never read again (see JobBoardAdapter._read_details).
    described: frozenset[str] = field(default_factory=frozenset)
    # When set (company discovery's searched roles), only jobs whose title
    # it accepts have their detail read.
    prefer: Callable[[str], bool] | None = None
    # When set, a provider with a search of its own lists only what matches
    # it: on a board of thousands, a full walk stops before the right job.
    # Such a listing is partial, so its adapter never calls it complete.
    search: str | None = None


# Key under which an adapter's detail read is attached to its listing entry
# (the entry dicts belong to one scan alone).
DETAIL_KEY = "__inroad_detail"
_DETAIL_PHASE_MARGIN_SECONDS = 5.0


class _DetailBudget:
    """The Budget SafeFetcher sees for a detail read: the read was already
    reserved from the detail allowance, so this only enforces the shared
    deadline and never touches max_total_requests."""

    def __init__(self, parent: JobBoardBudget) -> None:
        self._parent = parent

    def consume_request(self) -> None:
        self._parent.check_deadline()

    def check_deadline(self) -> None:
        self._parent.check_deadline()


@dataclass
class RawListing:
    entries: list[Any]
    paginated: bool = False
    end_proven: bool = True
    declared_total: int | None = None
    interrupted: ScanReason | None = None


class JobBoardAdapter(ABC):
    provider: JobProvider
    # True for providers whose listing lacks the description and which
    # override the detail hooks below (Workday, iCIMS): the ingestion
    # service then looks up which of the board's jobs are already described.
    reads_details: bool = False

    def __init__(self, capabilities: ProviderCapabilities | None = None) -> None:
        self._capabilities = capabilities or CAPABILITIES[self.provider]

    # --- what a concrete provider supplies -------------------------------

    @abstractmethod
    def allowed_hosts(self, ref: BoardRef) -> frozenset[str]: ...

    @abstractmethod
    def listing_url(self, ref: BoardRef, *, skip: int = 0, limit: int | None = None) -> str:
        """The one place a request URL is built: a fixed API host plus an
        escaped, validated token. `skip`/`limit` apply to paginated
        providers only."""

    @abstractmethod
    async def _collect(self, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> RawListing: ...

    @abstractmethod
    def _entry_id(self, entry: dict[str, Any]) -> str | None: ...

    @abstractmethod
    def _to_job(
        self, entry: dict[str, Any], external_id: str, text_budget: TextBudget
    ) -> NormalizedJob:
        """Raise MalformedEntry if a required field is unusable. Pass
        `text_budget` to build_job so descriptions share the scan's HTML
        parsing allowance."""

    def _is_listed(self, entry: dict[str, Any]) -> bool:
        return True

    # --- optional per-job detail reads -------------------------------------
    # A provider whose listing lacks the description overrides these three;
    # the base selects which jobs to read, bounds them and absorbs failures.

    def _detail_url(self, ref: BoardRef, entry: dict[str, Any]) -> str | None:
        """The detail URL for one entry, built from the board's fixed host
        and validated entry fields. None: this provider has no detail read."""
        return None

    def _entry_title(self, entry: dict[str, Any]) -> str:
        return ""

    async def _read_detail(
        self, url: str, ref: BoardRef, ctx: ScanContext, stats: ScanStats
    ) -> dict[str, Any] | None:
        """Fetch and parse one detail page into the fields _to_job reads
        from entry[DETAIL_KEY]. None or ScanAbort: unreadable, skipped."""
        return None

    # --- the common flow --------------------------------------------------

    async def scan(self, ref: BoardRef, ctx: ScanContext, observed_at: datetime) -> BoardScan:
        stats = ScanStats()
        try:
            listing = await self._collect(ref, ctx, stats)
        except ScanAbort as exc:
            return BoardScan.failed(ref, observed_at, exc.reason, stats)

        await self._read_details(listing, ref, ctx, stats)
        jobs, seen_ids, facts = self._account_for(listing, ctx.policy, stats)
        stats.entries_seen = facts.entries
        stats.jobs_normalized = len(jobs)
        stats.dropped_malformed = facts.dropped_malformed
        outcome, reason = classify_scan(facts, self._capabilities, ctx.policy)
        return BoardScan(
            ref=ref,
            observed_at=observed_at,
            outcome=outcome,
            reason=reason,
            jobs=jobs,
            seen_external_ids=frozenset(seen_ids),
            stats=stats,
            completed_at=datetime.now(UTC),
        )

    async def _read_details(
        self, listing: RawListing, ref: BoardRef, ctx: ScanContext, stats: ScanStats
    ) -> None:
        """Reads the detail of up to max_detail_reads_per_board jobs, in
        listing order (newest first on the providers that use this), never
        one whose description is already stored, and - with ctx.prefer -
        only jobs it accepts. Each read is reserved from the run's detail
        allowance first; once that is spent (or the deadline is near) the
        rest are simply not read. A failed read never fails the scan: the
        job is ingested from its listing entry with `detail_skipped`."""
        chosen: list[tuple[dict[str, Any], str]] = []
        seen: set[str] = set()
        for entry in listing.entries:
            if len(chosen) >= ctx.policy.max_detail_reads_per_board:
                break
            if not isinstance(entry, dict) or not self._is_listed(entry):
                continue
            external_id = self._entry_id(entry)
            if external_id is None or external_id in seen or external_id in ctx.described:
                continue
            seen.add(external_id)
            if ctx.prefer is not None and not ctx.prefer(self._entry_title(entry)):
                continue
            url = self._detail_url(ref, entry)
            if url is not None:
                chosen.append((entry, url))
        if not chosen:
            return

        semaphore = asyncio.Semaphore(max(1, ctx.policy.detail_concurrency))
        detail_ctx = ScanContext(
            fetcher=ctx.fetcher,
            budget=_DetailBudget(ctx.budget),  # type: ignore[arg-type]
            policy=ctx.policy,
        )

        async def read(entry: dict[str, Any], url: str) -> None:
            async with semaphore:
                if not ctx.budget.try_reserve_detail_read():
                    return
                stats.details_read += 1
                try:
                    detail = await self._read_detail(url, ref, detail_ctx, stats)
                except ScanAbort:
                    detail = None
                if detail is None:
                    stats.details_failed += 1
                    return
                entry[DETAIL_KEY] = detail

        # The whole phase ends a margin before the stage deadline, so a slow
        # detail read can never push the scan past it (which would cost the
        # listing too): reads still in flight are dropped, finished ones kept.
        window = ctx.budget.remaining_time() - _DETAIL_PHASE_MARGIN_SECONDS
        if window <= 0:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*(read(entry, url) for entry, url in chosen)), timeout=window
            )

    def _account_for(
        self, listing: RawListing, policy: JobBoardPolicy, stats: ScanStats
    ) -> tuple[list[NormalizedJob], set[str], ListingFacts]:
        text_budget = TextBudget(policy.max_html_chars_per_scan)
        jobs: list[NormalizedJob] = []
        seen_ids: set[str] = set()
        missing_ids = duplicate_ids = dropped = 0
        over_cap = len(listing.entries) > policy.max_jobs_per_board

        for entry in listing.entries[: policy.max_jobs_per_board]:
            if not isinstance(entry, dict):
                missing_ids += 1
                continue
            if not self._is_listed(entry):
                continue
            external_id = self._entry_id(entry)
            if external_id is None:
                missing_ids += 1
                continue
            if external_id in seen_ids:
                duplicate_ids += 1
                continue
            seen_ids.add(external_id)
            try:
                jobs.append(self._to_job(entry, external_id, text_budget))
            except MalformedEntry:
                dropped += 1

        stats.descriptions_skipped = text_budget.skipped
        facts = ListingFacts(
            entries=len(listing.entries),
            missing_ids=missing_ids,
            duplicate_ids=duplicate_ids,
            dropped_malformed=dropped,
            over_cap=over_cap,
            paginated=listing.paginated,
            end_proven=listing.end_proven,
            declared_total=listing.declared_total,
            interrupted=listing.interrupted,
        )
        return jobs, seen_ids, facts

    async def _get_json(self, url: str, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> Any:
        """GET `url` (always built from a fixed host and a validated token)
        and return parsed JSON, or raise ScanAbort with a generic reason."""
        body = await self._request(url, ref, ctx, stats, accept=_JSON_CONTENT_TYPES)
        return _parse_json(body, stats)

    async def _post_json(
        self, url: str, payload: dict[str, Any], ref: BoardRef, ctx: ScanContext, stats: ScanStats
    ) -> Any:
        """POST a fixed, adapter-built JSON query to `url` (for listing APIs
        that only take POST) and return parsed JSON. Never follows a
        redirect (see SafeFetcher.fetch)."""
        body = await self._request(
            url,
            ref,
            ctx,
            stats,
            accept=_JSON_CONTENT_TYPES,
            json_body=json.dumps(payload, separators=(",", ":")).encode(),
        )
        return _parse_json(body, stats)

    async def _get_html(self, url: str, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> str:
        """GET a provider-hosted HTML listing page as text. The caller
        parses it; nothing on the page is ever fetched."""
        body = await self._request(url, ref, ctx, stats, accept=_HTML_CONTENT_TYPES)
        stats.pages_fetched += 1
        return body.decode("utf-8", errors="replace")

    async def _request(
        self,
        url: str,
        ref: BoardRef,
        ctx: ScanContext,
        stats: ScanStats,
        *,
        accept: tuple[str, ...],
        json_body: bytes | None = None,
    ) -> bytes:
        stats.requests_made += 1
        try:
            response = await ctx.fetcher.fetch(
                url,
                budget=ctx.budget,
                accept_content_types=accept,
                allowed_hosts=self.allowed_hosts(ref),
                json_body=json_body,
            )
        except JobBoardBudgetExceededError as exc:
            raise ScanAbort(exc.reason) from exc
        except FetchError as exc:
            raise ScanAbort(
                _FETCH_FAILURE_TO_REASON.get(exc.reason, ScanReason.NETWORK_ERROR)
            ) from exc

        if not response.is_success:
            raise ScanAbort(_reason_for_status(response.status_code))
        return response.body


def _parse_json(body: bytes, stats: ScanStats) -> Any:
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise ScanAbort(ScanReason.MALFORMED_RESPONSE) from exc
    stats.pages_fetched += 1
    return payload


def _reason_for_status(status_code: int) -> ScanReason:
    if status_code == 404:
        return ScanReason.BOARD_NOT_FOUND
    if status_code == 429:
        return ScanReason.RATE_LIMITED
    if status_code >= 500:
        return ScanReason.PROVIDER_UNAVAILABLE
    return ScanReason.UNEXPECTED_STATUS


def path_token(token: str) -> str:
    """A board token as a single, fully escaped URL path segment."""
    return quote(token, safe="")


def entries_at(payload: Any, key: str) -> list[Any]:
    """`payload[key]` as a list, or ScanAbort if the shape is wrong."""
    if not isinstance(payload, dict) or not isinstance(payload.get(key), list):
        raise ScanAbort(ScanReason.MALFORMED_RESPONSE)
    return payload[key]
