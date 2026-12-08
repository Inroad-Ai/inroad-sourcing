"""Search the job index by a chip's filters. No web search, no board scan:
one read of postings already held, so it answers in milliseconds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import job_reads
from app.schemas.job_index_search import (
    JobIndexSearchRequest,
    JobIndexSearchResponse,
    JobIndexSearchResult,
)
from app.services.job_index import FRESH_FOR, title_terms
from app.utils.countries import country_code

SNIPPET_CHARS = 200


async def search(
    db: AsyncSession, request: JobIndexSearchRequest, *, now: datetime | None = None
) -> JobIndexSearchResponse:
    now = now or datetime.now(UTC)
    countries = _countries(request.country)
    keywords = _clean(request.keywords)
    roles = [terms for role in request.roles if (terms := title_terms(role))]
    # Nothing to narrow by: the whole index is not an answer.
    if not (roles or keywords or request.city or countries or request.remote):
        return JobIndexSearchResponse(results=[])
    rows = await job_reads.search_postings(
        db,
        job_reads.PostingSearch(
            roles=roles,
            keywords=keywords,
            city=(request.city or "").strip() or None,
            countries=countries,
            remote=request.remote,
            posted_since=now - timedelta(days=request.max_age_days),
            seen_since=now - FRESH_FOR,
            limit=request.max_results,
        ),
    )
    return JobIndexSearchResponse(results=[_result(row) for row in _one_per_title(rows)])


def _one_per_title(rows: list[job_reads.IndexPostingRow]) -> list[job_reads.IndexPostingRow]:
    seen: set[tuple[str, str]] = set()
    kept = []
    for row in rows:
        key = (row.domain, row.title.lower())
        if key not in seen:
            seen.add(key)
            kept.append(row)
    return kept


def _clean(values: list[str]) -> list[str]:
    return list(dict.fromkeys(" ".join(v.split()) for v in values if v.strip()))


def _countries(value: str | list[str] | None) -> list[str]:
    items = [value] if isinstance(value, str) else list(value or [])
    codes = (country_code(item) for item in items)
    return sorted({code for code in codes if code})


def _result(row: job_reads.IndexPostingRow) -> JobIndexSearchResult:
    text = " ".join((row.description_text or "").split())
    return JobIndexSearchResult(
        domain=row.domain,
        title=row.title,
        url=row.source_url,
        provider=row.provider,
        posting_date=row.posted_at.date() if row.posted_at else None,
        city=_city(row.locations),
        country=row.country,
        workplace_type=row.workplace_type,
        description_snippet=text[:SNIPPET_CHARS] or None,
    )


def _city(locations: list[str]) -> str | None:
    return locations[0].split(",")[0].strip() or None if locations else None
