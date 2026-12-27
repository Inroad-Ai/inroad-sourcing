"""Greenhouse Job Board API.
Docs: https://docs.greenhouse.io/job-board.html
  GET https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs?content=true
No authentication; pagination is not documented for this endpoint."""

from __future__ import annotations

import dataclasses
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
from app.ats.normalize import (
    TextBudget,
    build_job,
    coerce_external_id,
    parse_iso_datetime,
    unescape_markup,
)
from app.domain.job_board import BoardRef, JobProvider, NormalizedJob, ScanReason, ScanStats

_API_HOST = "boards-api.greenhouse.io"


class GreenhouseAdapter(JobBoardAdapter):
    provider = JobProvider.GREENHOUSE
    # Only when the listing with every description is over the size limit.
    reads_details = True

    def allowed_hosts(self, ref: BoardRef) -> frozenset[str]:
        return frozenset({_API_HOST})

    def listing_url(self, ref: BoardRef, *, skip: int = 0, limit: int | None = None) -> str:
        return f"{_jobs_url(ref)}?content=true"

    async def _collect(self, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> RawListing:
        try:
            payload = await self._get_json(self.listing_url(ref), ref, ctx, stats)
        except ScanAbort as exc:
            if exc.reason is not ScanReason.RESPONSE_TOO_LARGE:
                raise
            # A very large board: list the jobs without their descriptions,
            # then read those of the jobs that matter one by one.
            payload = await self._get_json(_jobs_url(ref), ref, ctx, stats)
        return RawListing(entries=entries_at(payload, "jobs"), declared_total=_total(payload))

    def _entry_id(self, entry: dict[str, Any]) -> str | None:
        return coerce_external_id(entry.get("id"))

    def _entry_title(self, entry: dict[str, Any]) -> str:
        title = entry.get("title")
        return title if isinstance(title, str) else ""

    def _detail_url(self, ref: BoardRef, entry: dict[str, Any]) -> str | None:
        external_id = self._entry_id(entry)
        if "content" in entry or external_id is None or not external_id.isdigit():
            return None
        return f"{_jobs_url(ref)}/{external_id}"

    async def _read_detail(
        self, url: str, ref: BoardRef, ctx: ScanContext, stats: ScanStats
    ) -> dict[str, Any] | None:
        payload = await self._get_json(url, ref, ctx, stats)
        return payload if isinstance(payload, dict) and "content" in payload else None

    def _to_job(
        self, entry: dict[str, Any], external_id: str, text_budget: TextBudget
    ) -> NormalizedJob:
        detail = entry.get(DETAIL_KEY)
        listed_without_text = "content" not in entry and not isinstance(detail, dict)
        if isinstance(detail, dict):
            entry = {**entry, **detail}
        location = entry.get("location")
        departments = entry.get("departments")
        job = build_job(
            external_id=external_id,
            title=entry.get("title"),
            source_url=entry.get("absolute_url"),
            locations=[location.get("name")] if isinstance(location, dict) else [],
            department=_first_name(departments),
            # The list docs do not show first_published; fall back to nothing
            # rather than reporting updated_at as a publish date.
            posted_at=parse_iso_datetime(entry.get("first_published")),
            provider_updated_at=parse_iso_datetime(entry.get("updated_at")),
            description=unescape_markup(entry.get("content")),
            text_budget=text_budget,
            link_html=[unescape_markup(entry.get("content"))],
        )
        if job is None:
            raise MalformedEntry
        return dataclasses.replace(job, detail_skipped=True) if listed_without_text else job


def _jobs_url(ref: BoardRef) -> str:
    return f"https://{_API_HOST}/v1/boards/{path_token(ref.token)}/jobs"


def _total(payload: Any) -> int | None:
    meta = payload.get("meta") if isinstance(payload, dict) else None
    total = meta.get("total") if isinstance(meta, dict) else None
    return total if isinstance(total, int) and not isinstance(total, bool) else None


def _first_name(items: Any) -> Any:
    if isinstance(items, list) and items and isinstance(items[0], dict):
        return items[0].get("name")
    return None
