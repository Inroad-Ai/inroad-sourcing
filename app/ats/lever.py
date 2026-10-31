"""Lever Postings API.
Docs: https://github.com/lever/postings-api
  GET https://api.lever.co/v0/postings/{site}?mode=json&skip=N&limit=M
  (EU: https://api.eu.lever.co/v0/postings/{site})
Only published postings are returned. Pagination is skip/limit; the default
and maximum page size are not documented, so a short page is never read as
the end of the list - only an empty page is."""

from __future__ import annotations

from typing import Any

from app.ats.base import (
    JobBoardAdapter,
    MalformedEntry,
    RawListing,
    ScanAbort,
    ScanContext,
    path_token,
)
from app.ats.normalize import (
    TextBudget,
    build_job,
    coerce_external_id,
    employment_type,
    parse_epoch_millis,
    workplace_type,
)
from app.domain.job_board import (
    EU_REGION,
    BoardRef,
    JobProvider,
    NormalizedJob,
    ScanReason,
    ScanStats,
)

_API_HOSTS = {"global": "api.lever.co", EU_REGION: "api.eu.lever.co"}


class LeverAdapter(JobBoardAdapter):
    provider = JobProvider.LEVER

    def allowed_hosts(self, ref: BoardRef) -> frozenset[str]:
        return frozenset({_host(ref)})

    def listing_url(self, ref: BoardRef, *, skip: int = 0, limit: int | None = None) -> str:
        url = f"https://{_host(ref)}/v0/postings/{path_token(ref.token)}?mode=json&skip={skip}"
        return url if limit is None else f"{url}&limit={limit}"

    async def _collect(self, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> RawListing:
        policy = ctx.policy
        entries: list[Any] = []
        for page in range(policy.max_pages_per_board):
            url = self.listing_url(ref, skip=len(entries), limit=policy.page_size)
            try:
                payload = await self._get_json(url, ref, ctx, stats)
                if not isinstance(payload, list):
                    raise ScanAbort(ScanReason.MALFORMED_RESPONSE)
            except ScanAbort as exc:
                if page == 0:
                    raise  # nothing usable yet: the whole scan failed
                return _listing(entries, interrupted=exc.reason)

            if not payload:
                return _listing(entries, end_proven=True)
            entries.extend(payload)
            if len(entries) > policy.max_jobs_per_board:
                break
        return _listing(entries, end_proven=False)

    def _entry_id(self, entry: dict[str, Any]) -> str | None:
        return coerce_external_id(entry.get("id"))

    def _to_job(
        self, entry: dict[str, Any], external_id: str, text_budget: TextBudget
    ) -> NormalizedJob:
        categories = entry.get("categories")
        categories = categories if isinstance(categories, dict) else {}
        all_locations = categories.get("allLocations")
        job = build_job(
            external_id=external_id,
            title=entry.get("text"),
            source_url=entry.get("hostedUrl"),
            locations=all_locations
            if isinstance(all_locations, list)
            else [categories.get("location")],
            workplace=workplace_type(entry.get("workplaceType")),
            department=categories.get("department"),
            employment=employment_type(categories.get("commitment")),
            posted_at=parse_epoch_millis(entry.get("createdAt")),
            description=entry.get("descriptionPlain") or entry.get("description"),
            text_budget=text_budget,
            country=entry.get("country"),
            link_html=_link_html(entry),
        )
        if job is None:
            raise MalformedEntry
        return job


def _link_html(entry: dict[str, Any]) -> list[Any]:
    lists = entry.get("lists")
    items = (
        [item.get("content") for item in lists if isinstance(item, dict)]
        if isinstance(lists, list)
        else []
    )
    return [entry.get("description"), entry.get("additional"), *items]


def _host(ref: BoardRef) -> str:
    return _API_HOSTS.get(ref.region, _API_HOSTS["global"])


def _listing(
    entries: list[Any],
    *,
    end_proven: bool = False,
    interrupted: ScanReason | None = None,
) -> RawListing:
    return RawListing(
        entries=entries,
        paginated=True,
        end_proven=end_proven,
        interrupted=interrupted,
    )
