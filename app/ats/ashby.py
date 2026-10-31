"""Ashby public job-posting API.
Docs: https://developers.ashbyhq.com/docs/public-job-posting-api
  GET https://api.ashbyhq.com/posting-api/job-board/{JOB_BOARD_NAME}
No authentication; pagination is not documented. `isListed: false` marks a
posting that is reachable only by direct link, so it is not part of the
public listing. Ashby builds `jobUrl` from a pattern, so it may not resolve
for organisations with no hosted board - it is stored as data only."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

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
    coerce_external_id,
    employment_type,
    parse_iso_datetime,
    workplace_type,
)
from app.domain.job_board import BoardRef, JobProvider, NormalizedJob, ScanStats, WorkplaceType

_API_HOST = "api.ashbyhq.com"
_UUID = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


class AshbyAdapter(JobBoardAdapter):
    provider = JobProvider.ASHBY

    def allowed_hosts(self, ref: BoardRef) -> frozenset[str]:
        return frozenset({_API_HOST})

    def listing_url(self, ref: BoardRef, *, skip: int = 0, limit: int | None = None) -> str:
        return f"https://{_API_HOST}/posting-api/job-board/{path_token(ref.token)}"

    async def _collect(self, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> RawListing:
        payload = await self._get_json(self.listing_url(ref), ref, ctx, stats)
        return RawListing(entries=entries_at(payload, "jobs"))

    def _is_listed(self, entry: dict[str, Any]) -> bool:
        return entry.get("isListed") is not False

    def _entry_id(self, entry: dict[str, Any]) -> str | None:
        # The docs list no `id` field, though live responses are reported to
        # carry one. Deriving it from the job URL is gated on a capability
        # flag that stays off until id == URL UUID is verified.
        external_id = coerce_external_id(entry.get("id"))
        if external_id is None and self._capabilities.id_fallback_from_url:
            return _uuid_from_url(entry.get("jobUrl"))
        return external_id

    def _to_job(
        self, entry: dict[str, Any], external_id: str, text_budget: TextBudget
    ) -> NormalizedJob:
        secondary = entry.get("secondaryLocations")
        extra_locations = (
            [item.get("location") for item in secondary if isinstance(item, dict)]
            if isinstance(secondary, list)
            else []
        )
        workplace = workplace_type(entry.get("workplaceType"))
        if workplace is None and entry.get("isRemote") is True:
            workplace = WorkplaceType.REMOTE
        job = build_job(
            external_id=external_id,
            title=entry.get("title"),
            source_url=entry.get("jobUrl"),
            locations=[entry.get("location"), *extra_locations],
            workplace=workplace,
            department=entry.get("department"),
            employment=employment_type(entry.get("employmentType")),
            # Ashby documents publishedAt as the *last* publish time.
            posted_at=parse_iso_datetime(entry.get("publishedAt")),
            description=entry.get("descriptionHtml") or entry.get("descriptionPlain"),
            text_budget=text_budget,
            country=_address_country(entry.get("address")),
            link_html=[entry.get("descriptionHtml")],
        )
        if job is None:
            raise MalformedEntry
        return job


def _address_country(address: Any) -> Any:
    postal = address.get("postalAddress") if isinstance(address, dict) else None
    return postal.get("addressCountry") if isinstance(postal, dict) else None


def _uuid_from_url(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    last = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    return last if _UUID.match(last) else None
