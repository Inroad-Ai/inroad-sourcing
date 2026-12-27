"""SmartRecruiters Posting API.
Docs: https://developers.smartrecruiters.com/reference/postings-list
  GET https://api.smartrecruiters.com/v1/companies/{company}/postings?limit=100&offset=N
No authentication. Pagination is limit/offset (max 100 per page); the
response carries `totalFound` and a `content` array. An unknown company
returns an empty listing rather than a 404, so absence is never read as
closure (`empty_listing_authoritative` stays off). `q` searches the
company's postings. The listing has no job description: it comes from a
per-posting detail read (GET .../postings/{id} -> jobAd.sections), made for a
bounded number of jobs per scan by the base (JobBoardAdapter._read_details)."""

from __future__ import annotations

import dataclasses
from typing import Any
from urllib.parse import quote, urlencode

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
    clean_str,
    coerce_external_id,
    employment_type,
    parse_iso_datetime,
)
from app.domain.job_board import (
    BoardRef,
    JobProvider,
    NormalizedJob,
    ScanReason,
    ScanStats,
    WorkplaceType,
)

_API_HOST = "api.smartrecruiters.com"
_JOBS_HOST = "jobs.smartrecruiters.com"
_MAX_SEARCH_PAGES = 3
_AD_SECTIONS = ("jobDescription", "qualifications", "additionalInformation", "companyDescription")


class SmartRecruitersAdapter(JobBoardAdapter):
    provider = JobProvider.SMARTRECRUITERS
    reads_details = True

    def allowed_hosts(self, ref: BoardRef) -> frozenset[str]:
        return frozenset({_API_HOST})

    def listing_url(self, ref: BoardRef, *, skip: int = 0, limit: int | None = None) -> str:
        size = 100 if limit is None else limit
        return (
            f"https://{_API_HOST}/v1/companies/{path_token(ref.token)}"
            f"/postings?limit={size}&offset={skip}"
        )

    async def _collect(self, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> RawListing:
        policy = ctx.policy
        entries: list[Any] = []
        declared_total: int | None = None
        for page in range(policy.max_pages_per_board):
            url = self.listing_url(ref, skip=len(entries), limit=policy.page_size)
            if ctx.search:
                url += "&" + urlencode({"q": ctx.search})
            try:
                payload = await self._get_json(url, ref, ctx, stats)
            except ScanAbort as exc:
                if page == 0:
                    raise  # nothing usable yet: the whole scan failed
                return _listing(entries, declared_total, interrupted=exc.reason)

            content = entries_at(payload, "content")
            if declared_total is None:
                declared_total = _total_found(payload)
            if not content:
                return _listing(entries, declared_total, end_proven=not ctx.search)
            entries.extend(content)
            if declared_total is not None and len(entries) >= declared_total:
                return _listing(entries, declared_total, end_proven=not ctx.search)
            if len(entries) > policy.max_jobs_per_board:
                break
            if ctx.search and page + 1 >= _MAX_SEARCH_PAGES:
                break
        return _listing(entries, declared_total, end_proven=False)

    def _entry_id(self, entry: dict[str, Any]) -> str | None:
        return coerce_external_id(entry.get("id"))

    def _entry_title(self, entry: dict[str, Any]) -> str:
        title = entry.get("name")
        return title if isinstance(title, str) else ""

    def _detail_url(self, ref: BoardRef, entry: dict[str, Any]) -> str | None:
        external_id = self._entry_id(entry)
        if external_id is None:
            return None
        return (
            f"https://{_API_HOST}/v1/companies/{path_token(ref.token)}"
            f"/postings/{path_token(external_id)}"
        )

    async def _read_detail(
        self, url: str, ref: BoardRef, ctx: ScanContext, stats: ScanStats
    ) -> dict[str, Any] | None:
        payload = await self._get_json(url, ref, ctx, stats)
        ad = payload.get("jobAd") if isinstance(payload, dict) else None
        sections = ad.get("sections") if isinstance(ad, dict) else None
        if not isinstance(sections, dict):
            return None
        texts = [
            section["text"]
            for name in _AD_SECTIONS
            if isinstance(section := sections.get(name), dict)
            and isinstance(section.get("text"), str)
        ]
        return {"description": "\n".join(texts) or None}

    def _to_job(
        self, entry: dict[str, Any], external_id: str, text_budget: TextBudget
    ) -> NormalizedJob:
        detail = entry.get(DETAIL_KEY)
        description = detail.get("description") if isinstance(detail, dict) else None
        job = build_job(
            external_id=external_id,
            title=entry.get("name"),
            source_url=_posting_url(entry, external_id),
            locations=[_location(entry)],
            workplace=_workplace(entry.get("location")),
            department=_label(entry.get("department")),
            employment=employment_type(_label(entry.get("typeOfEmployment"))),
            posted_at=parse_iso_datetime(entry.get("releasedDate")),
            description=description,
            link_html=[description],
            text_budget=text_budget,
        )
        if job is None:
            raise MalformedEntry
        if isinstance(detail, dict):
            return job
        return dataclasses.replace(job, detail_skipped=True)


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


def _total_found(payload: Any) -> int | None:
    total = payload.get("totalFound") if isinstance(payload, dict) else None
    return total if isinstance(total, int) and not isinstance(total, bool) else None


def _posting_url(entry: dict[str, Any], external_id: str) -> str | None:
    """Public posting page, built from the company identifier the listing
    carries. Returns None (a malformed entry) when it is missing, rather
    than inventing a link."""
    company = entry.get("company")
    identifier = company.get("identifier") if isinstance(company, dict) else None
    if not isinstance(identifier, str) or not identifier:
        return None
    return f"https://{_JOBS_HOST}/{quote(identifier, safe='')}/{external_id}"


def _location(entry: dict[str, Any]) -> Any:
    location = entry.get("location")
    if not isinstance(location, dict):
        return None
    return location.get("fullLocation") or _join_location(location)


def _join_location(location: dict[str, Any]) -> str | None:
    parts = [location.get("city"), location.get("region"), location.get("country")]
    joined = ", ".join(clean_str(part, max_chars=200) or "" for part in parts if part)
    return joined or None


def _workplace(location: Any) -> WorkplaceType | None:
    if not isinstance(location, dict):
        return None
    if location.get("remote") is True:
        return WorkplaceType.REMOTE
    if location.get("hybrid") is True:
        return WorkplaceType.HYBRID
    return None


def _label(value: Any) -> Any:
    return value.get("label") if isinstance(value, dict) else None
