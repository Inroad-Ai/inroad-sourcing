"""Workable embedded job-board API.
Docs: https://workable.readme.io/docs/jobs
  GET https://apply.workable.com/api/v1/widget/accounts/{account}?details=true
No authentication. The whole public board comes back in one response under
`jobs`, and `details=true` adds each posting's HTML description. `telecommuting`
marks a remote posting."""

from __future__ import annotations

from typing import Any

from app.ats.base import (
    JobBoardAdapter,
    MalformedEntry,
    RawListing,
    ScanContext,
    entries_at,
    path_token,
)
from app.ats.normalize import (
    TextBudget,
    build_job,
    clean_str,
    coerce_external_id,
    employment_type,
    parse_iso_datetime,
)
from app.domain.job_board import (
    BoardRef,
    JobProvider,
    NormalizedJob,
    ScanStats,
    WorkplaceType,
)

_API_HOST = "apply.workable.com"


class WorkableAdapter(JobBoardAdapter):
    provider = JobProvider.WORKABLE

    def allowed_hosts(self, ref: BoardRef) -> frozenset[str]:
        return frozenset({_API_HOST})

    def listing_url(self, ref: BoardRef, *, skip: int = 0, limit: int | None = None) -> str:
        return f"https://{_API_HOST}/api/v1/widget/accounts/{path_token(ref.token)}?details=true"

    async def _collect(self, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> RawListing:
        payload = await self._get_json(self.listing_url(ref), ref, ctx, stats)
        return RawListing(entries=entries_at(payload, "jobs"))

    def _entry_id(self, entry: dict[str, Any]) -> str | None:
        return coerce_external_id(entry.get("shortcode"))

    def _to_job(
        self, entry: dict[str, Any], external_id: str, text_budget: TextBudget
    ) -> NormalizedJob:
        job = build_job(
            external_id=external_id,
            title=entry.get("title"),
            source_url=entry.get("url") or entry.get("shortlink"),
            locations=_locations(entry),
            workplace=WorkplaceType.REMOTE if entry.get("telecommuting") is True else None,
            department=entry.get("department"),
            employment=employment_type(entry.get("employment_type")),
            posted_at=parse_iso_datetime(entry.get("published_on")),
            description=entry.get("description"),
            text_budget=text_budget,
        )
        if job is None:
            raise MalformedEntry
        return job


def _locations(entry: dict[str, Any]) -> list[str | None]:
    locations = entry.get("locations")
    if isinstance(locations, list) and locations:
        return [_join(loc) for loc in locations if isinstance(loc, dict)]
    return [_join(entry)]


def _join(source: dict[str, Any]) -> str | None:
    parts = [
        source.get("city"),
        source.get("region") or source.get("state"),
        source.get("country"),
    ]
    joined = ", ".join(clean_str(part, max_chars=200) or "" for part in parts if part)
    return joined or None
