"""Recruitee public offers API.
Docs: https://docs.recruitee.com/reference/offers
  GET https://{company}.recruitee.com/api/offers/
No authentication. The whole public board comes back in one response under
`offers`. Unlike the other providers the host is not fixed: each company has
its own subdomain, so `allowed_hosts` is derived from the already-validated
token (one label, so it cannot widen the host). `published_at` is sent as
"YYYY-MM-DD HH:MM:SS UTC", which is normalized to ISO-8601 before parsing."""

from __future__ import annotations

from typing import Any

from app.ats.base import (
    JobBoardAdapter,
    MalformedEntry,
    RawListing,
    ScanContext,
    entries_at,
)
from app.ats.normalize import (
    TextBudget,
    build_job,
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

_PLACE_PARTS = ("city", "state", "country")


class RecruiteeAdapter(JobBoardAdapter):
    provider = JobProvider.RECRUITEE

    def allowed_hosts(self, ref: BoardRef) -> frozenset[str]:
        return frozenset({_host(ref)})

    def listing_url(self, ref: BoardRef, *, skip: int = 0, limit: int | None = None) -> str:
        return f"https://{_host(ref)}/api/offers/"

    async def _collect(self, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> RawListing:
        payload = await self._get_json(self.listing_url(ref), ref, ctx, stats)
        return RawListing(entries=entries_at(payload, "offers"))

    def _entry_id(self, entry: dict[str, Any]) -> str | None:
        return coerce_external_id(entry.get("id"))

    def _to_job(
        self, entry: dict[str, Any], external_id: str, text_budget: TextBudget
    ) -> NormalizedJob:
        job = build_job(
            external_id=external_id,
            title=entry.get("title"),
            source_url=entry.get("careers_url"),
            locations=_places(entry),
            country=entry.get("country_code"),
            workplace=_workplace(entry),
            department=entry.get("department"),
            # Codes are compound ("fulltime_permanent"); the first part is
            # the employment type.
            employment=employment_type(_first_part(entry.get("employment_type_code"))),
            posted_at=parse_iso_datetime(_iso(entry.get("published_at"))),
            description=entry.get("description"),
            text_budget=text_budget,
        )
        if job is None:
            raise MalformedEntry
        return job


def _host(ref: BoardRef) -> str:
    return f"{ref.token}.recruitee.com"


def _places(entry: dict[str, Any]) -> list[Any]:
    """Every place an offer is open in. `location` names only the first of
    them, and reads just "Remote job" for a remote one: a company hiring
    remotely in nine countries posts nine such offers."""
    given = entry.get("locations")
    places = [
        ", ".join(part for part in map(place.get, _PLACE_PARTS) if isinstance(part, str) and part)
        for place in (given if isinstance(given, list) else [])
        if isinstance(place, dict)
    ]
    return [place for place in places if place] or [entry.get("location")]


def _workplace(entry: dict[str, Any]) -> WorkplaceType | None:
    if entry.get("remote") is True:
        return WorkplaceType.REMOTE
    if entry.get("hybrid") is True:
        return WorkplaceType.HYBRID
    if entry.get("on_site") is True:
        return WorkplaceType.ONSITE
    return None


def _first_part(value: Any) -> Any:
    return value.split("_")[0] if isinstance(value, str) else value


def _iso(value: Any) -> Any:
    """ "2026-10-20 09:44:13 UTC" -> an ISO-8601 string parse_iso_datetime
    understands. Non-strings and other shapes pass through untouched."""
    if isinstance(value, str) and value.endswith(" UTC"):
        return value[: -len(" UTC")].replace(" ", "T") + "Z"
    return value
