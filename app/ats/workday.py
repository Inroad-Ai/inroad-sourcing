"""Workday career sites (the "CXS" JSON API the public career site itself
calls). Not an officially documented API - verified live on 2026-11-05:
  POST https://{tenant}.{shard}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
  body {"appliedFacets": {}, "limit": N, "offset": M, "searchText": ""}
No authentication. A GET on the same path is a 400, so this is the one
adapter that POSTs (a fixed, read-only query; redirects are never followed).

Observed behavior, none of it verified enough to flip a capability flag:
- `limit` above 20 is a 400, so pages are at most 20 entries.
- `total` is only meaningful on the first page (offset 0); later pages
  report 0. It may also be capped (a 2000-job board reported exactly 2000).
- Paging past the end does NOT return an empty page (Adobe, 275 jobs:
  offset 295 returned 20 entries), so end_of_list_by_empty_page must stay
  False; the walk ends on page 1's `total`. An unknown site is a 404; a
  case-swapped site name reached the same board (case-insensitive sites -
  board_key still keeps case until that is verified). A job posted during
  a walk can shift a posting onto two pages: the scan is then INCOMPLETE
  (duplicate_identifier), never a closure. Measured with
  scripts/validate_ats_provider*.py on 2026-11-05.
- The listing has no description, employment type or absolute posting
  date ("Posted 30+ Days Ago"). Those come from the per-job detail read
  (GET .../wday/cxs/{tenant}/{site}{externalPath} -> jobPostingInfo:
  jobDescription HTML, startDate, timeType, jobRequisitionLocation's
  alpha2 country), made for a bounded number of jobs per scan by the base
  (JobBoardAdapter._read_details). A job not read this scan is
  `detail_skipped`, so what an earlier read stored is kept.

The board ref carries the data-center shard ("wd5") as its `region` and
"<tenant>/<site>" as its token (see app/ats/detector.py)."""

from __future__ import annotations

import dataclasses
import json
import re
from typing import Any

from app.ats.base import (
    DETAIL_KEY,
    JobBoardAdapter,
    MalformedEntry,
    RawListing,
    ScanAbort,
    ScanContext,
    entries_at,
    path_token,
)
from app.ats.detector import WORKDAY_HOST_SUFFIX, is_valid_workday_shard, split_workday_token
from app.ats.normalize import (
    TextBudget,
    build_job,
    coerce_external_id,
    employment_type,
    parse_iso_datetime,
    workplace_type,
)
from app.domain.job_board import BoardRef, JobProvider, NormalizedJob, ScanReason, ScanStats

MAX_PAGE_SIZE = 20
_MAX_SEARCH_PAGES = 3
_JSON = ("application/json",)
# "3 Locations" is a count, not a place.
_LOCATION_COUNT = re.compile(r"^\d+\s+Locations?$", re.I)
# The posting URL needs the board's host and site, which an entry does not
# carry. _collect adds it to each freshly parsed entry under this key (the
# dicts belong to this scan alone), so _to_job stays free of scan state and
# concurrent scans of different boards cannot mix them up.
_POSTING_URL_KEY = "__inroad_posting_url"
_EXTERNAL_PATH = re.compile(r"^/job/[A-Za-z0-9_.~%()+,-]+(?:/[A-Za-z0-9_.~%()+,-]+)*$")


class WorkdayAdapter(JobBoardAdapter):
    provider = JobProvider.WORKDAY
    reads_details = True

    def allowed_hosts(self, ref: BoardRef) -> frozenset[str]:
        return frozenset({_host(ref)})

    def listing_url(self, ref: BoardRef, *, skip: int = 0, limit: int | None = None) -> str:
        # Paging is in the POST body; the URL is the same for every page.
        tenant, site = _parts(ref)
        return f"https://{_host(ref)}/wday/cxs/{path_token(tenant)}/{path_token(site)}/jobs"

    async def _collect(self, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> RawListing:
        policy = ctx.policy
        size = max(1, min(policy.page_size, MAX_PAGE_SIZE))
        url = self.listing_url(ref)
        entries: list[Any] = []
        declared_total: int | None = None
        for page in range(policy.max_pages_per_board):
            query = {"appliedFacets": {}, "limit": size, "offset": len(entries)}
            query["searchText"] = ctx.search or ""
            try:
                payload = await self._post_json(url, query, ref, ctx, stats)
                postings = entries_at(payload, "jobPostings")
            except ScanAbort as exc:
                if page == 0:
                    raise  # nothing usable yet: the whole scan failed
                return _listing(entries, declared_total, interrupted=exc.reason)

            if page == 0:
                declared_total = _total(payload)
            if not postings:
                return _listing(entries, declared_total, end_proven=not ctx.search)
            entries.extend(_with_posting_url(ref, posting) for posting in postings)
            if declared_total is not None and len(entries) >= declared_total:
                return _listing(entries, declared_total, end_proven=not ctx.search)
            if len(entries) > policy.max_jobs_per_board:
                break
            if ctx.search and page + 1 >= _MAX_SEARCH_PAGES:
                break  # closest matches come first
        return _listing(entries, declared_total, end_proven=False)

    def _entry_id(self, entry: dict[str, Any]) -> str | None:
        """The requisition id: the suffix after the last "_" of the posting
        path ("/job/US-CA-Santa-Clara/Engineer_JR2024421" -> "JR2024421"),
        which survives a title change; else the first bullet field, which
        boards use for the same id."""
        path = entry.get("externalPath")
        if isinstance(path, str) and "_" in path:
            found = coerce_external_id(path.rsplit("_", 1)[1])
            if found is not None:
                return found
        bullets = entry.get("bulletFields")
        if isinstance(bullets, list) and bullets:
            return coerce_external_id(bullets[0])
        return None

    def _entry_title(self, entry: dict[str, Any]) -> str:
        title = entry.get("title")
        return title if isinstance(title, str) else ""

    def _detail_url(self, ref: BoardRef, entry: dict[str, Any]) -> str | None:
        path = entry.get("externalPath")
        if not isinstance(path, str) or not _EXTERNAL_PATH.match(path):
            return None
        return f"{self.listing_url(ref).removesuffix('/jobs')}{path}"

    async def _read_detail(
        self, url: str, ref: BoardRef, ctx: ScanContext, stats: ScanStats
    ) -> dict[str, Any] | None:
        body = await self._request(url, ref, ctx, stats, accept=_JSON)
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return None
        info = payload.get("jobPostingInfo") if isinstance(payload, dict) else None
        if not isinstance(info, dict):
            return None
        return {
            "description": info.get("jobDescription"),
            "posted_at": parse_iso_datetime(info.get("startDate")),
            "employment": employment_type(info.get("timeType")),
            "workplace": workplace_type(info.get("remoteType")),
            "country": _requisition_country(info.get("jobRequisitionLocation")),
        }

    def _to_job(
        self, entry: dict[str, Any], external_id: str, text_budget: TextBudget
    ) -> NormalizedJob:
        detail = entry.get(DETAIL_KEY)
        d: dict[str, Any] = detail if isinstance(detail, dict) else {}
        job = build_job(
            external_id=external_id,
            title=entry.get("title"),
            source_url=entry.get(_POSTING_URL_KEY),
            locations=[_location(entry.get("locationsText"))],
            workplace=d.get("workplace") or workplace_type(entry.get("remoteType")),
            employment=d.get("employment"),
            posted_at=d.get("posted_at"),
            description=d.get("description"),
            country=d.get("country") or _leading_country(entry.get("locationsText")),
            text_budget=text_budget,
            link_html=[d.get("description")],
        )
        if job is None:
            raise MalformedEntry
        return job if d else dataclasses.replace(job, detail_skipped=True)


def _parts(ref: BoardRef) -> tuple[str, str]:
    parts = split_workday_token(ref.token)
    if parts is None or not is_valid_workday_shard(ref.region):
        raise ScanAbort(ScanReason.UNSAFE_URL)
    return parts


def _host(ref: BoardRef) -> str:
    tenant, _ = _parts(ref)
    return f"{tenant}.{ref.region}{WORKDAY_HOST_SUFFIX}"


def _with_posting_url(ref: BoardRef, posting: Any) -> Any:
    if isinstance(posting, dict):
        posting[_POSTING_URL_KEY] = _posting_url(ref, posting.get("externalPath"))
    return posting


def _posting_url(ref: BoardRef, external_path: Any) -> str | None:
    """Public posting page: the board's own host and site plus the
    posting's path. Inert data, never fetched."""
    if not isinstance(external_path, str):
        return None
    if not _EXTERNAL_PATH.match(external_path):
        return None
    _, site = _parts(ref)
    return f"https://{_host(ref)}/{path_token(site)}{external_path}"


# "US, CA, Santa Clara": many boards lead with the ISO country code.
_LEADING_COUNTRY = re.compile(r"^([A-Z]{2}),\s*\S")


def _leading_country(value: Any) -> str | None:
    """The leading ISO code; build_job validates it (unknown codes drop)."""
    match = _LEADING_COUNTRY.match(value.strip()) if isinstance(value, str) else None
    return match.group(1) if match else None


def _requisition_country(location: Any) -> str | None:
    """jobRequisitionLocation.country.alpha2Code ("US"); build_job validates."""
    country = location.get("country") if isinstance(location, dict) else None
    code = country.get("alpha2Code") if isinstance(country, dict) else None
    return code if isinstance(code, str) else None


def _location(value: Any) -> Any:
    if isinstance(value, str) and _LOCATION_COUNT.match(value.strip()):
        return None
    return value


def _total(payload: Any) -> int | None:
    total = payload.get("total") if isinstance(payload, dict) else None
    return total if isinstance(total, int) and not isinstance(total, bool) and total > 0 else None


def _listing(
    entries: list[Any],
    declared_total: int | None,
    *,
    end_proven: bool = False,
    interrupted: ScanReason | None = None,
) -> RawListing:
    return RawListing(
        entries=entries,
        paginated=True,
        end_proven=end_proven,
        declared_total=declared_total,
        interrupted=interrupted,
    )
