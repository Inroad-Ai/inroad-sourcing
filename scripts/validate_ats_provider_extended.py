"""Extended manual provider validation - run by a person against real, public
boards, NEVER in CI (no test may depend on a live ATS).

scripts/validate_ats_provider.py prints a handful of raw facts for a human to
compare. This one checks the rest of what a capability flag has to rest on,
and computes the comparisons itself:

- pagination: a full Lever walk (every page, the exact terminal page, a second
  walk) against the un-paged listing - id sets, duplicates, ordering, stability;
- total-count semantics: Greenhouse `meta.total` against the entries received;
- identifiers: types, uniqueness, conformance to the charset the service
  accepts, and (Ashby) the id-versus-job-URL relationship;
- job URLs: scheme, hosts, id in the URL, and whether the service would store
  them;
- redirects: whether any request ended somewhere other than where it started;
- token casing: whether a case-swapped token reaches the same board;
- description encoding: how much of the raw text is markup / entity-escaped,
  and how much markup survives the service's own normalization;
- enumerations (workplace, employment type) and timestamps against the
  service's mappings and year range;
- what the real adapters would do with the real bytes (default capabilities,
  and a what-if with every capability granted - in memory only; nothing in
  app/ats/capabilities.py is touched);
- the production size caps against the real response sizes.

Every board section begins with `listing_state` - `ok`, `empty` (a valid
listing with no postings), `fetch_failed`, `http_error` or `malformed` - and
numeric facts are only produced for `ok` / `empty`. A failed fetch is therefore
never reported as a board with zero postings, and the run exits with status 2
when the primary listing could not be read.

It fetches through the same SafeFetcher the service uses (exact-host,
https-only, SSRF-checked), sequentially, with a pause between requests and a
hard request cap, and stops the moment the provider pushes back (HTTP 429 or
any 5xx). One caveat, inherited from SafeFetcher and identical to what the
service does: it retries 502 / 503 / 504 up to twice, immediately, BEFORE the
probe sees the response - so those three statuses cost up to three requests
(counted in `http_requests_made`) with no pause between them. 429 and every
other 5xx stop at the first response. Responses are analyzed in
memory (optionally cached in --cache-dir so re-running the analysis costs no
requests); only aggregate facts are printed - never job text. Do not point
--cache-dir inside the repository.

    uv run python scripts/validate_ats_provider_extended.py greenhouse gitlab
    uv run python scripts/validate_ats_provider_extended.py lever palantir --stability
    uv run python scripts/validate_ats_provider_extended.py ashby <board> --cache-dir /tmp/ats
    uv run python scripts/validate_ats_provider_extended.py workday adobe/external_experienced \
        --region wd5
    uv run python scripts/validate_ats_provider_extended.py icims careers-rambus

Workday is read the way the service reads it: its listing is a POST (the
query is cached with the URL), walked 20 at a time up to MAX_WORKDAY_PAGES;
iCIMS listing pages are HTML, parsed by the adapter's own parse_listing.

Use only boards you are comfortable probing; they are public, unauthenticated
endpoints and this is the same traffic the service would send."""

from __future__ import annotations

import argparse
import asyncio
import collections
import gzip
import hashlib
import json
import re
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ats import normalize  # noqa: E402
from app.ats.base import JobBoardAdapter, ScanAbort, ScanContext  # noqa: E402
from app.ats.capabilities import ProviderCapabilities  # noqa: E402
from app.ats.icims import job_posting_ld, parse_listing  # noqa: E402
from app.ats.registry import default_adapters  # noqa: E402
from app.domain.budget import JobBoardBudget  # noqa: E402
from app.domain.job_board import (  # noqa: E402
    DEFAULT_JOB_BOARD_POLICY,
    GLOBAL_REGION,
    BoardRef,
    JobBoardPolicy,
    JobProvider,
)
from app.net.fetcher import FetchError, SafeFetcher  # noqa: E402
from tests.mock_transport import StreamingMockTransport, streaming_response  # noqa: E402

# Capture-only limits, far above production's, so a board the service would
# reject for size can still be measured. Never used for ingestion.
CAPTURE_POLICY = JobBoardPolicy(
    max_response_bytes=96 * 1024 * 1024,
    max_decompressed_bytes=256 * 1024 * 1024,
    overall_timeout_seconds=600.0,
    read_timeout_seconds=60.0,
)
ALL_CAPABILITIES = ProviderCapabilities(
    single_response_complete=True,
    total_field_verified=True,
    end_of_list_by_empty_page=True,
    empty_listing_authoritative=True,
    id_fallback_from_url=True,
)
REPO_ROOT = Path(__file__).resolve().parents[1]
USABLE_STATES = ("ok", "empty")
MAX_LEVER_PAGES = 30  # a validation walk, bounded independently of production's 20
MAX_WORKDAY_PAGES = 30  # 600 postings at Workday's 20 per page
MAX_ICIMS_PAGES = 30
_ICIMS_NEXT = re.compile(r"""<link\b[^>]*\brel\s*=\s*["']next["']""", re.I)


class StopProbe(Exception):
    """The provider pushed back (429/5xx) or the request cap was reached."""


@dataclass
class Capture:
    url: str
    status: int | None  # None when the fetch itself failed
    content_type: str | None
    final_url: str | None
    body: bytes
    error: str | None = None  # a FetchError reason
    # The JSON body of a POST (Workday's listing query); None for a GET.
    # Replay matches on it, so each Workday page is served its own capture.
    request_body: bytes | None = None

    @property
    def payload(self) -> Any:
        try:
            return json.loads(self.body) if self.body else None
        except ValueError:
            return None


def cache_key(url: str, repeat: int = 0, body: bytes | None = None) -> str:
    """File stem of a cached response; the analysis script reads the same files.
    A POST's body is part of its identity (every Workday page shares one URL)."""
    if body is not None:
        url = f"{url}#{hashlib.sha1(body).hexdigest()}"
    return f"{hashlib.sha1(url.encode()).hexdigest()[:20]}.{repeat}"


class Prober:
    """Throttled, capped, cache-aware access to one provider."""

    def __init__(self, *, interval: float, max_requests: int, cache_dir: Path | None) -> None:
        if cache_dir is not None and cache_dir.resolve().is_relative_to(REPO_ROOT):
            # Cached responses are raw provider payloads (full job text). They
            # must never be one `git add` away from being committed.
            raise ValueError(f"--cache-dir must be outside the repository ({REPO_ROOT})")
        self._fetcher = SafeFetcher(CAPTURE_POLICY)
        self._budget = JobBoardBudget(CAPTURE_POLICY)
        self._interval = interval
        self._max_requests = max_requests
        self._cache_dir = cache_dir
        self._last = 0.0
        self.requests = 0  # logical fetches (what the caller asked for)
        self.captures: list[Capture] = []

    @property
    def http_requests(self) -> int:
        """Requests actually sent: SafeFetcher retries 502/503/504 internally and
        every attempt is charged to its budget."""
        return self._budget.requests_made

    async def aclose(self) -> None:
        await self._fetcher.aclose()

    def _cache_path(self, url: str, repeat: int, body: bytes | None = None) -> Path | None:
        return None if self._cache_dir is None else self._cache_dir / cache_key(url, repeat, body)

    async def get(
        self, adapter: JobBoardAdapter, ref: BoardRef, url: str, repeat: int = 0
    ) -> Capture:
        return await self._capture(adapter, ref, url, repeat, None)

    async def post(
        self, adapter: JobBoardAdapter, ref: BoardRef, url: str, query: dict[str, Any]
    ) -> Capture:
        """A POST of `query`, serialized exactly as the adapter serializes it
        (app.ats.base._post_json), so a replay of the real adapter matches."""
        body = json.dumps(query, separators=(",", ":")).encode()
        return await self._capture(adapter, ref, url, 0, body)

    async def _capture(
        self,
        adapter: JobBoardAdapter,
        ref: BoardRef,
        url: str,
        repeat: int,
        json_body: bytes | None,
    ) -> Capture:
        cached = self._cache_path(url, repeat, json_body)
        if cached is not None and cached.with_suffix(cached.suffix + ".json").exists():
            meta = json.loads(cached.with_suffix(cached.suffix + ".json").read_text())
            capture = Capture(
                **meta,
                body=cached.with_suffix(cached.suffix + ".body").read_bytes(),
                request_body=json_body,
            )
        else:
            capture = await self._fetch(adapter, ref, url, json_body)
            if cached is not None and capture.error is None:
                cached.parent.mkdir(parents=True, exist_ok=True)
                meta = {
                    k: v for k, v in capture.__dict__.items() if k not in ("body", "request_body")
                }
                cached.with_suffix(cached.suffix + ".json").write_text(json.dumps(meta))
                cached.with_suffix(cached.suffix + ".body").write_bytes(capture.body)
        self.captures.append(capture)
        return capture

    async def _fetch(
        self, adapter: JobBoardAdapter, ref: BoardRef, url: str, json_body: bytes | None = None
    ) -> Capture:
        if max(self.requests, self.http_requests) >= self._max_requests:
            raise StopProbe(f"request cap ({self._max_requests}) reached")
        wait = self._interval - (time.monotonic() - self._last)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last = time.monotonic()
        self.requests += 1
        try:
            response = await self._fetcher.fetch(
                url,
                budget=self._budget,
                allowed_hosts=adapter.allowed_hosts(ref),
                json_body=json_body,
            )
        except FetchError as exc:
            return Capture(
                url, None, None, None, b"", error=exc.reason.value, request_body=json_body
            )
        if response.status_code == 429 or response.status_code >= 500:
            raise StopProbe(f"{response.status_code} from {urlsplit(url).hostname} - stopping")
        return Capture(
            url,
            response.status_code,
            response.content_type,
            response.url,
            response.body,
            request_body=json_body,
        )


# --- generic analysis -------------------------------------------------------------


def pct(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def id_facts(raw_ids: list[Any]) -> dict[str, Any]:
    present = [i for i in raw_ids if i is not None]
    coerced = [normalize.coerce_external_id(i) for i in present]
    return {
        "count": len(raw_ids),
        "missing": len(raw_ids) - len(present),
        "types": dict(collections.Counter(type(i).__name__ for i in present)),
        "unique": len({str(i) for i in present}),
        "duplicates": len(present) - len({str(i) for i in present}),
        "accepted_by_service_charset": sum(1 for c in coerced if c is not None),
        "max_length": max((len(str(i)) for i in present), default=0),
    }


def url_facts(urls: list[Any], ids: list[Any], expected_hosts: set[str]) -> dict[str, Any]:
    strings = [u for u in urls if isinstance(u, str)]
    parts = [urlsplit(u) for u in strings]
    hosts = collections.Counter(p.hostname for p in parts)
    return {
        "present": len(strings),
        "absent": len(urls) - len(strings),
        "https": sum(1 for p in parts if p.scheme == "https"),
        "stored_by_service": sum(1 for u in strings if normalize.safe_url(u) is not None),
        "on_provider_hosts": sum(1 for p in parts if p.hostname in expected_hosts),
        "on_other_hosts": sum(1 for p in parts if p.hostname not in expected_hosts),
        "top_hosts": dict(hosts.most_common(5)),
        "contains_job_id": sum(
            1 for u, i in zip(urls, ids, strict=False) if isinstance(u, str) and str(i) in u
        ),
        "max_length": max((len(u) for u in strings), default=0),
        "query_strings": sum(1 for p in parts if p.query),
    }


def markup_facts(values: list[Any]) -> dict[str, Any]:
    texts = [v for v in values if isinstance(v, str) and v.strip()]
    return {
        "present": len(texts),
        "absent": len(values) - len(texts),
        "with_literal_tags": sum(1 for t in texts if "<" in t and ">" in t),
        "entity_escaped_tags": sum(1 for t in texts if "&lt;" in t),
        "with_amp_entities": sum(1 for t in texts if "&amp;" in t or "&nbsp;" in t or "&#" in t),
        "non_ascii": sum(1 for t in texts if not t.isascii()),
        "replacement_chars": sum(t.count("�") for t in texts),
        "max_chars": max((len(t) for t in texts), default=0),
        "over_input_cap": sum(1 for t in texts if len(t) > normalize._MAX_HTML_INPUT_CHARS),
    }


def normalized_text_facts(jobs: list[Any]) -> dict[str, Any]:
    texts = [j.description_text for j in jobs if j.description_text]
    return {
        "jobs": len(jobs),
        "with_description": len(texts),
        "skipped_by_budget": sum(1 for j in jobs if j.description_skipped),
        "residual_tags": sum(1 for t in texts if "<" in t and ">" in t),
        "residual_escaped_tags": sum(1 for t in texts if "&lt;" in t or "&gt;" in t),
        "residual_amp_entities": sum(
            1 for t in texts if "&amp;" in t or "&nbsp;" in t or "&#" in t
        ),
        "truncated_at_cap": sum(1 for t in texts if len(t) >= normalize.MAX_DESCRIPTION_CHARS),
        "locations_empty": sum(1 for j in jobs if not j.locations),
        "workplace_mapped": sum(1 for j in jobs if j.workplace_type is not None),
        "employment_mapped": sum(1 for j in jobs if j.employment_type is not None),
        "posted_at_present": sum(1 for j in jobs if j.posted_at is not None),
    }


def date_facts(values: list[Any], parser: Any) -> dict[str, Any]:
    present = [v for v in values if v not in (None, "")]
    parsed = [parser(v) for v in present]
    return {
        "present": len(present),
        "absent": len(values) - len(present),
        "parsed_in_range": sum(1 for p in parsed if p is not None),
        "dropped_unparseable_or_out_of_range": sum(1 for p in parsed if p is None),
    }


def value_counts(values: list[Any], limit: int = 12) -> dict[str, int]:
    return dict(collections.Counter(str(v) for v in values).most_common(limit))


def size_facts(captures: list[Capture]) -> dict[str, Any]:
    largest = max(captures, key=lambda c: len(c.body), default=None)
    if largest is None or not largest.body:
        return {}
    decoded = len(largest.body)
    policy = DEFAULT_JOB_BOARD_POLICY
    return {
        "largest_response_decoded_bytes": decoded,
        "largest_response_gzip_estimate_bytes": len(gzip.compress(largest.body, 6)),
        "production_decompressed_cap_bytes": policy.max_decompressed_bytes,
        "exceeds_production_decompressed_cap": decoded > policy.max_decompressed_bytes,
        "fraction_of_decompressed_cap": round(decoded / policy.max_decompressed_bytes, 2),
    }


def fetch_summary(captures: list[Capture]) -> dict[str, Any]:
    return {
        "requests": len(captures),
        "statuses": dict(collections.Counter(str(c.status or c.error) for c in captures)),
        "content_types": sorted({c.content_type for c in captures if c.content_type}),
        "ended_on_a_different_url": sum(
            1 for c in captures if c.final_url and c.final_url != c.url
        ),
        "fetch_errors": [c.error for c in captures if c.error],
    }


_LISTING_KEY = {
    JobProvider.GREENHOUSE: "jobs",
    JobProvider.ASHBY: "jobs",
    JobProvider.WORKABLE: "jobs",
    JobProvider.SMARTRECRUITERS: "content",
    JobProvider.RECRUITEE: "offers",
    JobProvider.WORKDAY: "jobPostings",
}


def icims_cards(capture: Capture) -> list[dict[str, Any]] | None:
    """The job cards on a captured iCIMS listing page, parsed by the adapter's
    own parser; None when the page is no listing at all."""
    host = urlsplit(capture.url).hostname or ""
    try:
        return parse_listing(capture.body.decode("utf-8", errors="replace"), host)
    except ScanAbort:
        return None


def icims_has_next(capture: Capture) -> bool:
    return bool(_ICIMS_NEXT.search(capture.body.decode("utf-8", errors="replace")))


def listing_state(provider: JobProvider, capture: Capture) -> str:
    """What the capture actually is - never inferred from an entry count."""
    if capture.error is not None:
        return "fetch_failed"
    if capture.status != 200:
        return "http_error"
    payload = capture.payload
    # Lever answers with a bare array; the others wrap the list under a
    # provider-specific key.
    if provider is JobProvider.LEVER:
        entries = payload if isinstance(payload, list) else None
    elif provider is JobProvider.ICIMS:
        entries = icims_cards(capture)
    else:
        entries = payload.get(_LISTING_KEY[provider]) if isinstance(payload, dict) else None
        entries = entries if isinstance(entries, list) else None
    if entries is None:
        return "malformed"
    return "empty" if not entries else "ok"


def unusable_listing(provider: JobProvider, capture: Capture) -> dict[str, Any] | None:
    """The facts to report instead of numbers when a listing is not usable."""
    state = listing_state(provider, capture)
    if state in USABLE_STATES:
        return None
    return {"listing_state": state, "status": capture.status, "fetch_error": capture.error}


# --- adapter replay (real adapter code, real bytes, no network) ------------------------


async def replay(
    provider: JobProvider,
    ref: BoardRef,
    captures: list[Capture],
    *,
    capabilities: ProviderCapabilities | None,
    policy: JobBoardPolicy,
) -> dict[str, Any]:
    # Keyed by URL and request body: every Workday listing page is a POST to
    # the same URL, told apart only by its query.
    by_key = {(c.url, c.request_body or b""): c for c in captures if c.status is not None}

    def handler(request: Any) -> Any:
        capture = by_key.get((str(request.url), request.content or b""))
        if capture is None:
            return streaming_response(404, content=b"not captured")
        # Serve what the wire carries: providers gzip (the fetcher asks for
        # it), so the production size caps apply to the compressed bytes and
        # to the decompressed bytes separately - exactly as in production.
        return streaming_response(
            capture.status or 0,
            content=gzip.compress(capture.body, 6),
            headers={
                "content-type": capture.content_type or "application/json",
                "content-encoding": "gzip",
            },
        )

    adapter = type(default_adapters()[provider])(capabilities)
    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    try:
        ctx = ScanContext(fetcher, JobBoardBudget(policy), policy)
        scan = await adapter.scan(ref, ctx, datetime.now(UTC))
    finally:
        await fetcher.aclose()
    return {
        "outcome": scan.outcome.value,
        "reason": scan.reason.value if scan.reason else None,
        "jobs": len(scan.jobs),
        "seen_ids": len(scan.seen_external_ids),
        "entries": scan.stats.entries_seen,
        "dropped_malformed": scan.stats.dropped_malformed,
        "descriptions_skipped": scan.stats.descriptions_skipped,
        "pages_fetched": scan.stats.pages_fetched,
        "_jobs": scan.jobs,
    }


def replay_summary(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if not k.startswith("_")}


# --- provider-specific probes ------------------------------------------------------------


async def probe_greenhouse(
    prober: Prober, adapter: JobBoardAdapter, ref: BoardRef, args: Any
) -> dict[str, Any]:
    listing = await prober.get(adapter, ref, adapter.listing_url(ref))
    if (failed := unusable_listing(ref.provider, listing)) is not None:
        return failed  # nothing else is meaningful, and it saves requests
    again = (
        await prober.get(adapter, ref, adapter.listing_url(ref), repeat=1)
        if args.stability
        else None
    )
    info = await prober.get(
        adapter, ref, f"https://boards-api.greenhouse.io/v1/boards/{quote(ref.token, safe='')}"
    )
    swapped = BoardRef(ref.provider, ref.token.swapcase(), ref.region)
    cased = (
        await prober.get(adapter, swapped, adapter.listing_url(swapped))
        if args.case_check and swapped.token != ref.token
        else None
    )

    payload = listing.payload
    entries = (
        payload["jobs"]
        if isinstance(payload, dict) and isinstance(payload.get("jobs"), list)
        else []
    )
    meta = payload.get("meta") if isinstance(payload, dict) else None
    ids = [e.get("id") for e in entries]
    cased_ids = (
        {str(e.get("id")) for e in (cased.payload or {}).get("jobs", [])}
        if cased is not None and isinstance(cased.payload, dict)
        else set()
    )
    facts: dict[str, Any] = {
        "listing_state": listing_state(ref.provider, listing),
        "listing_shape": sorted(payload.keys())
        if isinstance(payload, dict)
        else type(payload).__name__,
        "entries": len(entries),
        "meta": meta,
        "meta_total_equals_entries": isinstance(meta, dict) and meta.get("total") == len(entries),
        "fields_present_on_every_entry": {
            f: all(f in e for e in entries)
            for f in (
                "id",
                "title",
                "absolute_url",
                "location",
                "updated_at",
                "first_published",
                "content",
                "departments",
            )
        },
        "company_name_in_list": any("company_name" in e for e in entries),
        "ids": id_facts(ids),
        "internal_job_id_equals_id": sum(
            1 for e in entries if e.get("internal_job_id") == e.get("id")
        ),
        "job_urls": url_facts(
            [e.get("absolute_url") for e in entries],
            ids,
            {"boards.greenhouse.io", "job-boards.greenhouse.io"},
        ),
        "first_published": date_facts(
            [e.get("first_published") for e in entries], normalize.parse_iso_datetime
        ),
        "updated_at": date_facts(
            [e.get("updated_at") for e in entries], normalize.parse_iso_datetime
        ),
        "description_raw": markup_facts([e.get("content") for e in entries]),
        "board_info": {
            "status": info.status,
            "has_name": isinstance((info.payload or {}).get("name"), str)
            if isinstance(info.payload, dict)
            else False,
        },
        "token_case": {
            "swapped_token": swapped.token if cased else None,
            "status": cased.status if cased else None,
            "same_ids_as_original": cased_ids == {str(i) for i in ids}
            if cased and cased.status == 200
            else None,
        },
    }
    if again is not None:
        again_ids = {str(e.get("id")) for e in (again.payload or {}).get("jobs", [])}
        facts["stability_second_fetch"] = {
            "identical_id_set": again_ids == {str(i) for i in ids},
            "added": len(again_ids - {str(i) for i in ids}),
            "removed": len({str(i) for i in ids} - again_ids),
        }
    return facts


async def probe_lever(
    prober: Prober, adapter: JobBoardAdapter, ref: BoardRef, args: Any
) -> dict[str, Any]:
    page_size = DEFAULT_JOB_BOARD_POLICY.page_size
    default = await prober.get(adapter, ref, adapter.listing_url(ref, skip=0))
    if (failed := unusable_listing(ref.provider, default)) is not None:
        return failed

    async def walk(repeat: int) -> list[Capture]:
        """Exactly the adapter's walk: skip advances by the entries actually
        received, so the last request lands on skip == N (the exact terminal
        boundary), not on a multiple of the page size."""
        pages: list[Capture] = []
        received = 0
        for _ in range(MAX_LEVER_PAGES):
            url = adapter.listing_url(ref, skip=received, limit=page_size)
            page = await prober.get(adapter, ref, url, repeat=repeat)
            pages.append(page)
            if listing_state(ref.provider, page) != "ok":  # empty = the terminal page
                break
            received += len(page.payload)
        return pages

    pages = await walk(0)
    second = await walk(1) if args.stability else None
    swapped_ref = BoardRef(ref.provider, ref.token.swapcase(), ref.region)
    swapped = (
        await prober.get(adapter, swapped_ref, adapter.listing_url(swapped_ref, skip=0))
        if args.case_check and swapped_ref.token != ref.token
        else None
    )

    default_entries = default.payload if isinstance(default.payload, list) else []
    walked = [e for p in pages if isinstance(p.payload, list) for e in p.payload]
    sizes = [len(p.payload) if isinstance(p.payload, list) else None for p in pages]
    states = [listing_state(ref.provider, p) for p in pages]
    # A walk only counts as complete if every page was readable and it ended
    # on a valid empty page; comparisons from an incomplete walk would be noise
    # (a failed walk "equals" a failed listing: 0 == 0).
    walk_complete = all(state == "ok" for state in states[:-1]) and states[-1] == "empty"
    ids = [e.get("id") for e in walked]
    default_ids = [e.get("id") for e in default_entries]
    created = [e.get("createdAt") for e in walked if isinstance(e.get("createdAt"), int)]
    facts: dict[str, Any] = {
        "listing_state": listing_state(ref.provider, default),
        "default_listing_entries_no_limit": len(default_entries),
        "walk": {
            "complete": walk_complete,
            "page_states": states,
            "page_size_requested": page_size,
            "page_sizes": sizes,
            "terminal_page_is_empty_200": states[-1] == "empty",
            "terminal_requested_at_skip": len(walked),
            "entries_walked": len(walked),
            "equals_default_listing_count": (len(walked) == len(default_entries))
            if walk_complete
            else None,
            "same_id_set_as_default_listing": (
                {str(i) for i in ids} == {str(i) for i in default_ids}
            )
            if walk_complete
            else None,
            "duplicates_across_pages": len(ids) - len({str(i) for i in ids}),
            "pages_not_full_before_the_end": sum(
                1 for s in sizes[:-2] if s is not None and s < page_size
            ),
            "created_at_descending": created == sorted(created, reverse=True),
        },
        "ids": id_facts(ids),
        "job_urls_hosted": url_facts(
            [e.get("hostedUrl") for e in walked], ids, {"jobs.lever.co", "jobs.eu.lever.co"}
        ),
        "job_urls_apply": url_facts(
            [e.get("applyUrl") for e in walked], ids, {"jobs.lever.co", "jobs.eu.lever.co"}
        ),
        "created_at": date_facts(
            [e.get("createdAt") for e in walked], normalize.parse_epoch_millis
        ),
        "workplaceType_values": value_counts([e.get("workplaceType") for e in walked]),
        "commitment_values": value_counts(
            [(e.get("categories") or {}).get("commitment") for e in walked]
        ),
        "fields_present_on_every_entry": {
            f: all(f in e for e in walked)
            for f in (
                "id",
                "text",
                "hostedUrl",
                "createdAt",
                "categories",
                "descriptionPlain",
                "description",
                "lists",
            )
        },
        "description_plain_raw": markup_facts([e.get("descriptionPlain") for e in walked]),
        "description_html_raw": markup_facts([e.get("description") for e in walked]),
        "token_case": {
            "swapped_token": swapped_ref.token,
            "status": swapped.status if swapped else None,
        },
    }
    if second is not None:
        second_ids = {
            str(e.get("id")) for p in second if isinstance(p.payload, list) for e in p.payload
        }
        first_ids = {str(i) for i in ids}
        facts["stability_second_walk"] = {
            "identical_id_set": second_ids == first_ids,
            "added": len(second_ids - first_ids),
            "removed": len(first_ids - second_ids),
        }
    facts["_captures"] = [default, *pages, *([swapped] if swapped else [])]
    return facts


async def probe_ashby(
    prober: Prober, adapter: JobBoardAdapter, ref: BoardRef, args: Any
) -> dict[str, Any]:
    listing = await prober.get(adapter, ref, adapter.listing_url(ref))
    if (failed := unusable_listing(ref.provider, listing)) is not None:
        return failed
    again = (
        await prober.get(adapter, ref, adapter.listing_url(ref), repeat=1)
        if args.stability
        else None
    )
    swapped = BoardRef(ref.provider, ref.token.swapcase(), ref.region)
    cased = (
        await prober.get(adapter, swapped, adapter.listing_url(swapped))
        if args.case_check and swapped.token != ref.token
        else None
    )

    payload = listing.payload
    entries = (
        payload["jobs"]
        if isinstance(payload, dict) and isinstance(payload.get("jobs"), list)
        else []
    )
    ids = [e.get("id") for e in entries]
    id_matches_url = 0
    for e in entries:
        tail = urlsplit(str(e.get("jobUrl", ""))).path.rstrip("/").rsplit("/", 1)[-1]
        id_matches_url += bool(e.get("id")) and tail == e.get("id")
    listed = [e for e in entries if e.get("isListed") is not False]
    facts: dict[str, Any] = {
        "listing_state": listing_state(ref.provider, listing),
        "listing_shape": sorted(payload.keys())
        if isinstance(payload, dict)
        else type(payload).__name__,
        "api_version": payload.get("apiVersion") if isinstance(payload, dict) else None,
        "entries": len(entries),
        "isListed_values": value_counts([e.get("isListed") for e in entries]),
        "unlisted_entries": len(entries) - len(listed),
        "ids": id_facts(ids),
        "id_equals_job_url_last_segment": id_matches_url,
        "job_urls": url_facts([e.get("jobUrl") for e in entries], ids, {"jobs.ashbyhq.com"}),
        "apply_urls": url_facts([e.get("applyUrl") for e in entries], ids, {"jobs.ashbyhq.com"}),
        "published_at": date_facts(
            [e.get("publishedAt") for e in entries], normalize.parse_iso_datetime
        ),
        "workplaceType_values": value_counts([e.get("workplaceType") for e in entries]),
        "employmentType_values": value_counts([e.get("employmentType") for e in entries]),
        "isRemote_values": value_counts([e.get("isRemote") for e in entries]),
        "fields_present_on_every_entry": {
            f: all(f in e for e in entries)
            for f in (
                "id",
                "title",
                "jobUrl",
                "publishedAt",
                "isListed",
                "descriptionHtml",
                "descriptionPlain",
                "location",
            )
        },
        "description_html_raw": markup_facts([e.get("descriptionHtml") for e in entries]),
        "description_plain_raw": markup_facts([e.get("descriptionPlain") for e in entries]),
        "token_case": {
            "swapped_token": swapped.token if cased else None,
            "status": cased.status if cased else None,
            "error": cased.error if cased else None,
        },
    }
    if again is not None:
        first = {str(i) for i in ids}
        second = (
            {str(e.get("id")) for e in (again.payload or {}).get("jobs", [])}
            if isinstance(again.payload, dict)
            else set()
        )
        facts["stability_second_fetch"] = {
            "identical_id_set": first == second,
            "added": len(second - first),
            "removed": len(first - second),
        }
    facts["_captures"] = [listing]
    return facts


def _recruitee_date(value: Any) -> Any:
    """Recruitee sends "YYYY-MM-DD HH:MM:SS UTC"; normalize before parsing."""
    if isinstance(value, str) and value.endswith(" UTC"):
        return normalize.parse_iso_datetime(value[: -len(" UTC")].replace(" ", "T") + "Z")
    return normalize.parse_iso_datetime(value)


async def probe_smartrecruiters(
    prober: Prober, adapter: JobBoardAdapter, ref: BoardRef, args: Any
) -> dict[str, Any]:
    page_size = DEFAULT_JOB_BOARD_POLICY.page_size
    listing = await prober.get(adapter, ref, adapter.listing_url(ref, skip=0, limit=page_size))
    if (failed := unusable_listing(ref.provider, listing)) is not None:
        return failed
    swapped = BoardRef(ref.provider, ref.token.swapcase(), ref.region)
    cased = (
        await prober.get(adapter, swapped, adapter.listing_url(swapped, skip=0, limit=page_size))
        if args.case_check and swapped.token != ref.token
        else None
    )
    payload = listing.payload
    entries = payload.get("content") if isinstance(payload, dict) else None
    entries = entries if isinstance(entries, list) else []
    total = payload.get("totalFound") if isinstance(payload, dict) else None
    ids = [e.get("id") for e in entries]
    companies = [(e.get("company") or {}).get("identifier") for e in entries]
    constructed = [
        f"https://jobs.smartrecruiters.com/{c}/{normalize.coerce_external_id(i)}"
        for c, i in zip(companies, ids, strict=False)
        if isinstance(c, str) and normalize.coerce_external_id(i)
    ]
    facts: dict[str, Any] = {
        "listing_state": listing_state(ref.provider, listing),
        "listing_shape": sorted(payload.keys())
        if isinstance(payload, dict)
        else type(payload).__name__,
        "entries": len(entries),
        # total_field_verified: on a >100 job board totalFound must exceed the
        # first page; only then does equality with a full walk prove the count.
        "total_found": total,
        "total_found_exceeds_first_page": isinstance(total, int) and total > len(entries),
        "ids": id_facts(ids),
        "company_identifier_present": sum(1 for c in companies if isinstance(c, str) and c),
        "constructed_job_urls": url_facts(constructed, ids, {"jobs.smartrecruiters.com"}),
        "released_date": date_facts(
            [e.get("releasedDate") for e in entries], normalize.parse_iso_datetime
        ),
        "typeOfEmployment_values": value_counts(
            [(e.get("typeOfEmployment") or {}).get("label") for e in entries]
        ),
        "fields_present_on_every_entry": {
            f: all(f in e for e in entries)
            for f in ("id", "name", "releasedDate", "location", "department", "company")
        },
        "token_case": {
            "swapped_token": swapped.token if cased else None,
            "status": cased.status if cased else None,
        },
    }
    facts["_captures"] = [listing]
    return facts


async def probe_workable(
    prober: Prober, adapter: JobBoardAdapter, ref: BoardRef, args: Any
) -> dict[str, Any]:
    listing = await prober.get(adapter, ref, adapter.listing_url(ref))
    if (failed := unusable_listing(ref.provider, listing)) is not None:
        return failed
    payload = listing.payload
    entries = payload.get("jobs") if isinstance(payload, dict) else None
    entries = entries if isinstance(entries, list) else []
    ids = [e.get("shortcode") for e in entries]
    facts: dict[str, Any] = {
        "listing_state": listing_state(ref.provider, listing),
        "listing_shape": sorted(payload.keys())
        if isinstance(payload, dict)
        else type(payload).__name__,
        "entries": len(entries),
        "ids": id_facts(ids),
        "job_urls": url_facts([e.get("url") for e in entries], ids, {"apply.workable.com"}),
        "shortlink_urls": url_facts(
            [e.get("shortlink") for e in entries], ids, {"apply.workable.com"}
        ),
        "published_on": date_facts(
            [e.get("published_on") for e in entries], normalize.parse_iso_datetime
        ),
        "employment_type_values": value_counts([e.get("employment_type") for e in entries]),
        "telecommuting_values": value_counts([e.get("telecommuting") for e in entries]),
        "fields_present_on_every_entry": {
            f: all(f in e for e in entries)
            for f in (
                "title",
                "shortcode",
                "url",
                "published_on",
                "employment_type",
                "department",
                "description",
                "locations",
            )
        },
        "description_raw": markup_facts([e.get("description") for e in entries]),
    }
    facts["_captures"] = [listing]
    return facts


async def probe_recruitee(
    prober: Prober, adapter: JobBoardAdapter, ref: BoardRef, args: Any
) -> dict[str, Any]:
    listing = await prober.get(adapter, ref, adapter.listing_url(ref))
    if (failed := unusable_listing(ref.provider, listing)) is not None:
        return failed
    payload = listing.payload
    entries = payload.get("offers") if isinstance(payload, dict) else None
    entries = entries if isinstance(entries, list) else []
    ids = [e.get("id") for e in entries]
    facts: dict[str, Any] = {
        "listing_state": listing_state(ref.provider, listing),
        "listing_shape": sorted(payload.keys())
        if isinstance(payload, dict)
        else type(payload).__name__,
        "entries": len(entries),
        "ids": id_facts(ids),
        "careers_urls": url_facts(
            [e.get("careers_url") for e in entries], ids, {f"{ref.token}.recruitee.com"}
        ),
        "published_at": date_facts([e.get("published_at") for e in entries], _recruitee_date),
        "employment_type_code_values": value_counts(
            [e.get("employment_type_code") for e in entries]
        ),
        "remote_values": value_counts([e.get("remote") for e in entries]),
        "hybrid_values": value_counts([e.get("hybrid") for e in entries]),
        "fields_present_on_every_entry": {
            f: all(f in e for e in entries)
            for f in (
                "id",
                "title",
                "careers_url",
                "published_at",
                "employment_type_code",
                "department",
                "description",
                "location",
            )
        },
        "description_raw": markup_facts([e.get("description") for e in entries]),
    }
    facts["_captures"] = [listing]
    return facts


def _workday_query(offset: int, limit: int = 20) -> dict[str, Any]:
    # Same keys, order and page size as app.ats.workday, so replay matches.
    return {"appliedFacets": {}, "limit": limit, "offset": offset, "searchText": ""}


def _refused(exc: ScanAbort) -> dict[str, Any]:
    return {"listing_state": "fetch_failed", "status": None, "fetch_error": exc.reason.value}


async def probe_workday(
    prober: Prober, adapter: JobBoardAdapter, ref: BoardRef, args: Any
) -> dict[str, Any]:
    try:
        url = adapter.listing_url(ref)
    except ScanAbort as exc:  # a token the adapter refuses: nothing is sent
        return _refused(exc)
    first = await prober.post(adapter, ref, url, _workday_query(0))
    if (failed := unusable_listing(ref.provider, first)) is not None:
        return failed
    total = first.payload.get("total")
    entries: list[Any] = list(first.payload["jobPostings"])
    walk = [first]
    later_totals: list[Any] = []
    # total_field_verified: walk the listing and compare with page 1's total.
    while isinstance(total, int) and len(entries) < total and len(walk) < MAX_WORKDAY_PAGES:
        page = await prober.post(adapter, ref, url, _workday_query(len(entries)))
        walk.append(page)
        if listing_state(ref.provider, page) not in USABLE_STATES:
            break
        later_totals.append(page.payload.get("total"))
        got = page.payload["jobPostings"]
        if not got:
            break
        entries.extend(got)
    complete = isinstance(total, int) and len(entries) >= total
    facts: dict[str, Any] = {
        "listing_state": listing_state(ref.provider, first),
        "entries": len(entries),
        "total_on_first_page": total,
        "later_page_totals": value_counts(later_totals),
        "walk": {
            "pages": len(walk),
            "complete": complete,
            "stopped_at_page_cap": not complete and len(walk) >= MAX_WORKDAY_PAGES,
        },
    }
    ids = [adapter._entry_id(e) if isinstance(e, dict) else None for e in entries]
    facts["ids"] = id_facts(ids)
    facts["duplicate_ids"] = len([i for i in ids if i]) - len({i for i in ids if i})
    facts["location_counts_not_places"] = sum(
        1 for e in entries if isinstance(e, dict) and "Location" in str(e.get("locationsText"))
    )
    if complete:
        # end_of_list_by_empty_page: one page past the end.
        past = await prober.post(adapter, ref, url, _workday_query(len(entries) + 20))
        past_entries = past.payload.get("jobPostings") if isinstance(past.payload, dict) else None
        facts["past_end_page"] = {
            "status": past.status,
            "entries": len(past_entries) if isinstance(past_entries, list) else None,
        }
    # MAX_PAGE_SIZE in app/ats/workday.py rests on this being refused.
    over = await prober.post(adapter, ref, url, _workday_query(0, limit=21))
    facts["limit_21_status"] = over.status if over.error is None else over.error
    # empty_listing_authoritative: an unknown site on the same tenant.
    tenant = ref.token.split("/", 1)[0]
    missing = BoardRef(ref.provider, f"{tenant}/nonexistent-{secrets.token_hex(6)}", ref.region)
    gone = await prober.post(adapter, missing, adapter.listing_url(missing), _workday_query(0))
    facts["nonexistent_site"] = {
        "status": gone.status,
        "listing_state": listing_state(ref.provider, gone),
    }
    facts["detail_sample"] = await _detail_sample(
        prober, adapter, ref, entries, lambda c: _workday_detail_fields(c.payload)
    )
    facts["_captures"] = walk
    return facts


def _workday_detail_fields(payload: Any) -> dict[str, Any]:
    info = payload.get("jobPostingInfo") if isinstance(payload, dict) else None
    if not isinstance(info, dict):
        return {"job_posting_info": False}
    location = info.get("jobRequisitionLocation")
    country = location.get("country") if isinstance(location, dict) else None
    return {
        "job_posting_info": True,
        "description": bool(info.get("jobDescription")),
        "start_date_parses": normalize.parse_iso_datetime(info.get("startDate")) is not None,
        "time_type": info.get("timeType"),
        "alpha2_country": isinstance(country, dict) and bool(country.get("alpha2Code")),
    }


async def probe_icims(
    prober: Prober, adapter: JobBoardAdapter, ref: BoardRef, args: Any
) -> dict[str, Any]:
    try:
        first_url = adapter.listing_url(ref, skip=0)
    except ScanAbort as exc:
        return _refused(exc)
    first = await prober.get(adapter, ref, first_url)
    if (failed := unusable_listing(ref.provider, first)) is not None:
        return failed
    walk = [first]
    while icims_has_next(walk[-1]) and len(walk) < MAX_ICIMS_PAGES:
        page = await prober.get(adapter, ref, adapter.listing_url(ref, skip=len(walk)))
        if listing_state(ref.provider, page) not in USABLE_STATES:
            break
        walk.append(page)
    per_page = [icims_cards(page) or [] for page in walk]
    cards = [card for page in per_page for card in page]
    ids = [card["id"] for card in cards]
    facts: dict[str, Any] = {
        "listing_state": listing_state(ref.provider, first),
        "entries": len(cards),
        "pages_read": len(walk),
        "cards_per_page": [len(page) for page in per_page],
        # end_of_list: the last page read carries no rel="next".
        "last_page_has_no_next": not icims_has_next(walk[-1]),
        "ids": id_facts(ids),
        "duplicate_ids_across_pages": len(ids) - len(set(ids)),
        "fields_present_on_every_card": {
            field: all(card.get(field) for card in cards)
            for field in ("title", "location", "category")
        },
    }
    # What a page past the end returns: empty, an error, or a repeat?
    past = await prober.get(adapter, ref, adapter.listing_url(ref, skip=len(walk) + 5))
    past_cards = icims_cards(past) if past.status == 200 else None
    facts["past_end_page"] = {
        "status": past.status if past.error is None else past.error,
        "cards": None if past_cards is None else len(past_cards),
        "repeats_seen_ids": bool(past_cards) and bool({c["id"] for c in past_cards} & set(ids)),
    }
    # empty_listing_authoritative: a portal that does not exist.
    missing = BoardRef(ref.provider, f"careers-nonexistent-{secrets.token_hex(6)}", ref.region)
    gone = await prober.get(adapter, missing, adapter.listing_url(missing, skip=0))
    facts["nonexistent_portal"] = {
        "status": gone.status,
        "fetch_error": gone.error,
        "listing_state": listing_state(ref.provider, gone),
    }
    facts["detail_sample"] = await _detail_sample(
        prober, adapter, ref, cards, lambda c: _icims_detail_fields(c)
    )
    facts["_captures"] = walk
    return facts


def _icims_detail_fields(capture: Capture) -> dict[str, Any]:
    posting = job_posting_ld(capture.body.decode("utf-8", errors="replace"))
    if posting is None:
        return {"job_posting_ld": False}
    location = posting.get("jobLocation")
    first = location[0] if isinstance(location, list) and location else location
    address = first.get("address") if isinstance(first, dict) else None
    return {
        "job_posting_ld": True,
        "description": bool(posting.get("description")),
        "date_posted_parses": normalize.parse_iso_datetime(posting.get("datePosted")) is not None,
        "employment_type": posting.get("employmentType"),
        "address_country": isinstance(address, dict) and bool(address.get("addressCountry")),
        "job_location_type": posting.get("jobLocationType"),
    }


async def _detail_sample(
    prober: Prober,
    adapter: JobBoardAdapter,
    ref: BoardRef,
    entries: list[Any],
    read: Any,
) -> dict[str, Any] | None:
    """One job's detail, read the way the adapter reads it (its own URL
    builder): which fields the service's detail parsing will find."""
    for entry in entries:
        url = adapter._detail_url(ref, entry) if isinstance(entry, dict) else None
        if url is None:
            continue
        capture = await prober.get(adapter, ref, url)
        if capture.status != 200:
            return {"status": capture.status if capture.error is None else capture.error}
        return {"status": 200, **read(capture)}
    return None


PROBES = {
    JobProvider.GREENHOUSE: probe_greenhouse,
    JobProvider.LEVER: probe_lever,
    JobProvider.ASHBY: probe_ashby,
    JobProvider.SMARTRECRUITERS: probe_smartrecruiters,
    JobProvider.WORKABLE: probe_workable,
    JobProvider.RECRUITEE: probe_recruitee,
    JobProvider.WORKDAY: probe_workday,
    JobProvider.ICIMS: probe_icims,
}


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("provider", choices=[p.value for p in PROBES])
    parser.add_argument("token")
    parser.add_argument("--region", default=GLOBAL_REGION)
    parser.add_argument(
        "--stability", action="store_true", help="fetch the listing twice and compare"
    )
    parser.add_argument(
        "--no-case-check",
        dest="case_check",
        action="store_false",
        help="skip the case-swapped token request (it re-downloads the listing if the "
        "provider is case-insensitive - avoid it on very large boards)",
    )
    parser.add_argument("--interval", type=float, default=1.5, help="seconds between requests")
    parser.add_argument("--max-requests", type=int, default=40)
    parser.add_argument(
        "--cache-dir", type=Path, default=None, help="keep responses here (outside the repo)"
    )
    args = parser.parse_args()

    provider = JobProvider(args.provider)
    ref = BoardRef(provider, args.token, args.region)
    adapter = default_adapters()[provider]
    try:
        prober = Prober(
            interval=args.interval, max_requests=args.max_requests, cache_dir=args.cache_dir
        )
    except ValueError as exc:
        parser.error(str(exc))
    report: dict[str, Any] = {
        "provider": provider.value,
        "board": args.token,
        "region": args.region,
    }
    try:
        facts = await PROBES[provider](prober, adapter, ref, args)
        captured = facts.pop("_captures", prober.captures)
        report["facts"] = facts
        report["fetch"] = fetch_summary(prober.captures)
        report["sizes"] = size_facts(prober.captures)
        usable = [c for c in captured if c.status == 200]
        if usable and facts["listing_state"] in USABLE_STATES:
            report["adapter_replay"] = {}
            for label, caps, policy in (
                ("default_capabilities_default_policy", None, DEFAULT_JOB_BOARD_POLICY),
                (
                    "all_capabilities_what_if_default_policy",
                    ALL_CAPABILITIES,
                    DEFAULT_JOB_BOARD_POLICY,
                ),
                ("all_capabilities_what_if_capture_policy", ALL_CAPABILITIES, CAPTURE_POLICY),
            ):
                result = await replay(
                    provider, ref, prober.captures, capabilities=caps, policy=policy
                )
                report["adapter_replay"][label] = replay_summary(result)
                if label.endswith("capture_policy"):
                    report["description_after_normalization"] = normalized_text_facts(
                        result["_jobs"]
                    )
    except StopProbe as stop:
        report["stopped"] = str(stop)
    finally:
        report["requests_made"] = max(prober.requests, getattr(prober, "http_requests", 0))
        report["logical_fetches"] = prober.requests
        await prober.aclose()
    print(json.dumps(report, indent=2, default=str))
    if "stopped" in report:
        sys.exit(3)  # the provider pushed back or the request cap was hit: a partial run
    if report.get("facts", {}).get("listing_state") not in USABLE_STATES:
        sys.exit(2)  # the primary listing could not be read: no numbers above to trust


if __name__ == "__main__":
    asyncio.run(main())
