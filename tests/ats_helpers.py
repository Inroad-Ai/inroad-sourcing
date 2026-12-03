"""Builders shared by the ATS tests. Provider payloads are synthetic and
shaped after the official docs (Greenhouse Job Board API, Lever Postings
API, Ashby public job-posting API); replace or extend them with sanitized
captures once the manual provider validation has been done."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.ats.capabilities import ProviderCapabilities
from app.domain.job_board import (
    BoardDiscoverySource,
    BoardRef,
    BoardScan,
    DiscoveredBoard,
    JobProvider,
    NormalizedJob,
    ScanOutcome,
    ScanReason,
    ScanStats,
)
from tests.mock_transport import StreamingMockTransport, streaming_response

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

# Every guarantee verified: lets adapter tests reach COMPLETE. Production
# defaults are all False (see app/ats/capabilities.py).
VERIFIED = ProviderCapabilities(
    single_response_complete=True,
    total_field_verified=True,
    end_of_list_by_empty_page=True,
    empty_listing_authoritative=True,
    id_fallback_from_url=True,
)

ACME_GREENHOUSE = BoardRef(JobProvider.GREENHOUSE, "acme")
ACME_LEVER = BoardRef(JobProvider.LEVER, "acme")
ACME_ASHBY = BoardRef(JobProvider.ASHBY, "acme")
ACME_SMARTRECRUITERS = BoardRef(JobProvider.SMARTRECRUITERS, "acme")
ACME_WORKABLE = BoardRef(JobProvider.WORKABLE, "acme")
ACME_RECRUITEE = BoardRef(JobProvider.RECRUITEE, "acme")


def at(hours: float = 0, minutes: float = 0) -> datetime:
    return T0 + timedelta(hours=hours, minutes=minutes)


def discovered(
    ref: BoardRef = ACME_GREENHOUSE,
    source: BoardDiscoverySource = BoardDiscoverySource.CAREERS_PAGE_LINK,
    url: str | None = "https://acme.com/careers",
) -> DiscoveredBoard:
    return DiscoveredBoard(ref=ref, source=source, discovered_from_url=url)


def job(external_id: str, title: str = "Engineer", **overrides: Any) -> NormalizedJob:
    fields: dict[str, Any] = {
        "external_id": external_id,
        "title": title,
        "source_url": f"https://boards.example.com/{external_id}",
        "content_hash": f"hash-{external_id}-{title}",
    }
    fields.update(overrides)
    return NormalizedJob(**fields)


def scan(
    jobs: list[NormalizedJob] | None = None,
    *,
    observed_at: datetime = T0,
    outcome: ScanOutcome = ScanOutcome.COMPLETE,
    reason: ScanReason | None = None,
    seen: set[str] | None = None,
    ref: BoardRef = ACME_GREENHOUSE,
) -> BoardScan:
    jobs = jobs or []
    ids = {j.external_id for j in jobs} | (seen or set())
    return BoardScan(
        ref=ref,
        observed_at=observed_at,
        outcome=outcome,
        reason=reason,
        jobs=jobs,
        seen_external_ids=frozenset(ids),
        stats=ScanStats(entries_seen=len(ids), jobs_normalized=len(jobs)),
        completed_at=observed_at,
    )


def json_response(payload: Any, status: int = 200) -> httpx.Response:
    return streaming_response(
        status, content=json.dumps(payload).encode(), headers={"content-type": "application/json"}
    )


def transport_for(handler: Callable[[httpx.Request], httpx.Response]) -> StreamingMockTransport:
    return StreamingMockTransport(handler)


# --- provider payload builders -------------------------------------------


def greenhouse_job(job_id: int = 1, title: str = "Engineer", **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": job_id,
        "internal_job_id": job_id + 1000,
        "title": title,
        "updated_at": "2026-01-02T10:00:00-05:00",
        "first_published": "2025-12-01T10:00:00-05:00",
        "location": {"name": "Remote - US"},
        "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{job_id}",
        "content": "<p>Build <b>things</b>.</p>",
        "departments": [{"name": "Engineering"}],
    }
    entry.update(overrides)
    return entry


def greenhouse_payload(entries: list[dict[str, Any]], *, total: int | None = None) -> dict:
    return {"jobs": entries, "meta": {"total": len(entries) if total is None else total}}


def lever_posting(posting_id: str = "p1", text: str = "Engineer", **overrides: Any) -> dict:
    entry: dict[str, Any] = {
        "id": posting_id,
        "text": text,
        "hostedUrl": f"https://jobs.lever.co/acme/{posting_id}",
        "createdAt": 1767268800000,
        "workplaceType": "remote",
        "categories": {
            "location": "London",
            "allLocations": ["London", "Remote"],
            "department": "Engineering",
            "commitment": "Full-time",
        },
        "descriptionPlain": "Build things.",
    }
    entry.update(overrides)
    return entry


def ashby_job(job_id: str = "11111111-1111-1111-1111-111111111111", **overrides: Any) -> dict:
    entry: dict[str, Any] = {
        "id": job_id,
        "title": "Engineer",
        "department": "Engineering",
        "employmentType": "FullTime",
        "location": "Berlin",
        "secondaryLocations": [{"location": "Remote"}],
        "isRemote": True,
        "isListed": True,
        "publishedAt": "2026-01-02T10:00:00.000+00:00",
        "jobUrl": f"https://jobs.ashbyhq.com/acme/{job_id}",
        "descriptionHtml": "<p>Build things.</p>",
    }
    entry.update(overrides)
    return entry


def smartrecruiters_posting(
    posting_id: str = "744000157427223", name: str = "Engineer", **overrides: Any
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": posting_id,
        "name": name,
        "releasedDate": "2026-01-02T10:00:00.000Z",
        "location": {
            "city": "Berlin",
            "region": "BE",
            "country": "de",
            "remote": False,
            "hybrid": False,
            "fullLocation": "Berlin, Germany",
        },
        "department": {"label": "Engineering"},
        "typeOfEmployment": {"label": "Full-time"},
        "company": {"identifier": "acme"},
    }
    entry.update(overrides)
    return entry


def smartrecruiters_payload(
    entries: list[dict[str, Any]], *, total: int | None = None, offset: int = 0, limit: int = 100
) -> dict:
    return {
        "offset": offset,
        "limit": limit,
        "totalFound": len(entries) if total is None else total,
        "content": entries,
    }


def workable_job(shortcode: str = "81B46579FE", title: str = "Engineer", **overrides: Any) -> dict:
    entry: dict[str, Any] = {
        "title": title,
        "shortcode": shortcode,
        "employment_type": "Full-time",
        "telecommuting": True,
        "department": "Engineering",
        "url": f"https://apply.workable.com/acme/j/{shortcode}/",
        "shortlink": f"https://apply.workable.com/j/{shortcode}",
        "published_on": "2026-01-02",
        "locations": [{"country": "Germany", "city": "Berlin", "region": "BE"}],
        "description": "<p>Build things.</p>",
    }
    entry.update(overrides)
    return entry


def workable_account(jobs: list[dict[str, Any]], **overrides: Any) -> dict:
    account: dict[str, Any] = {"name": "Acme", "description": "About Acme", "jobs": jobs}
    account.update(overrides)
    return account


def recruitee_offer(offer_id: int = 2790209, title: str = "Engineer", **overrides: Any) -> dict:
    entry: dict[str, Any] = {
        "id": offer_id,
        "title": title,
        "slug": "engineer",
        "careers_url": f"https://acme.recruitee.com/o/{offer_id}",
        "department": "Engineering",
        "employment_type_code": "fulltime_permanent",
        "remote": True,
        "hybrid": False,
        "on_site": False,
        "published_at": "2026-01-02 10:00:00 UTC",
        "location": "Berlin, Germany",
        "description": "<p>Build things.</p>",
    }
    entry.update(overrides)
    return entry


def recruitee_payload(offers: list[dict[str, Any]], **overrides: Any) -> dict:
    payload: dict[str, Any] = {"offers": offers}
    payload.update(overrides)
    return payload
