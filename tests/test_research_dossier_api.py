"""GET /v1/company-research/{id}/dossier (schema version 2) and freshness
reuse on POST /v1/company-research (max_age_seconds)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from app.db import crawl_result as crawl_result_db
from app.db import research_run as research_run_db
from app.domain.extraction import ExtractorType
from app.domain.research_outcomes import CLAIM_TTL, MAX_ATTEMPTS
from app.domain.website_crawl import CrawlStats, WebsiteCrawlResult
from app.models.domain_job_board import DomainJobBoard
from app.models.evidence_excerpt import EvidenceExcerpt
from app.models.job_board import JobBoard
from app.models.job_posting import JobPosting
from app.models.research_run import ResearchRun
from app.models.structured_fact import StructuredFact
from app.services import research_memory
from tests.test_research_ownership import API, INTEL, as_, client, code, create, pool  # noqa: F401
from tests.test_research_results_api import _document

pytestmark = pytest.mark.asyncio


def _fact(run_id, fact_type, value, extractor, key=None) -> StructuredFact:
    return StructuredFact(
        id=uuid.uuid4(),
        research_run_id=run_id,
        fact_type=fact_type,
        value=value,
        identity_key=key or f"{fact_type}:{json.dumps(value, sort_keys=True)}",
        extractor=extractor,
        extractor_version="v1",
        provider="gemini",
        model="test-model",
    )


_AUGMENTATION = {"provider": "olostep", "calls": 2, "max_calls": 4, "cache_hits": 0}


def _crawl_summary(domain: str, augmentation: dict | None = None) -> dict:
    now = datetime.now(UTC)
    return crawl_result_db.to_summary_dict(
        WebsiteCrawlResult(
            domain=domain,
            root_url=f"https://{domain}",
            documents=[],
            started_at=now,
            completed_at=now,
            stats=CrawlStats(requests_made=7),
            warnings=[],
            augmentation=augmentation or _AUGMENTATION,
        )
    )


async def _completed(
    c,
    db_session,
    request_id,
    *,
    domain="acme.com",
    pages=("home", "about"),
    facts=(),
    summary=None,
    careers_openings=None,
    augmentation=None,
):
    run_id = (await create(c, API, request_id, domain=domain)).json()["id"]
    run_uuid = uuid.UUID(run_id)
    claim = await research_run_db.claim_run(
        db_session, run_id=run_uuid, ttl=CLAIM_TTL, max_attempts=MAX_ATTEMPTS
    )
    docs = {
        page: _document(run_uuid, f"https://{domain}/{page}", page, f"{page} text " * 10)
        for page in pages
    }
    db_session.add_all(docs.values())
    await db_session.flush()
    for fact_type, value, extractor, page, excerpt in facts:
        fact = _fact(run_uuid, fact_type, value, extractor)
        db_session.add(fact)
        await db_session.flush()
        db_session.add(
            EvidenceExcerpt(
                id=uuid.uuid4(),
                fact_id=fact.id,
                source_document_id=docs[page].id,
                excerpt=excerpt,
                chunk_index=0,
            )
        )
    await db_session.flush()
    await research_run_db.complete_run(
        db_session,
        claim=claim,
        discovery_result=None,
        crawl_summary=_crawl_summary(domain, augmentation),
        extraction_summary=summary,
        jobs_summary=None,
        careers_openings=careers_openings,
    )
    return run_id


async def _board(db_session, domain, *, checked, complete, postings):
    board = JobBoard(
        id=uuid.uuid4(),
        provider="greenhouse",
        region="us",
        board_token=domain.split(".")[0],
        board_token_key=domain.split(".")[0],
        last_checked_at=checked,
        last_complete_scan_at=complete,
    )
    db_session.add(board)
    await db_session.flush()
    db_session.add(
        DomainJobBoard(
            domain=domain,
            board_id=board.id,
            first_discovered_at=checked,
            last_discovered_at=checked,
            discovery_source="careers_page_link",
            discovered_from_url=f"https://{domain}/careers",
        )
    )
    for i, (title, status, seen) in enumerate(postings):
        db_session.add(
            JobPosting(
                board_id=board.id,
                external_id=str(i),
                title=title,
                source_url=f"https://boards.greenhouse.io/acme/jobs/{i}",
                locations=["Remote"],
                department="Engineering",
                description_text="You will report to our Head of Platform. "
                + "We use Python and Postgres. "
                + "Build things. " * 100,
                country="DE",
                content_hash=f"h{i}",
                status=status,
                first_seen_at=seen,
                last_seen_at=seen,
                closed_at=seen if status == "closed" else None,
            )
        )
    await db_session.flush()


async def test_dossier_groups_facts_and_states_coverage(pool, db_session):  # noqa: F811
    summary = {
        "stats": {
            "llm_calls": 5,
            "llm_retries": 1,
            "input_tokens": 900,
            "output_tokens": 80,
            "usage_source": "provider_budget",
        },
        "warnings": [
            {
                "code": "provider_failure",
                "message": "provider failure: Gemini rejected (400)",
                "extractor": "engineering",
                "fact_type": None,
            },
        ],
    }
    async with client() as c:
        run_id = await _completed(
            c,
            db_session,
            "dossier-1",
            pages=("home", "about", "products", "team", "engineering", "careers"),
            facts=[
                (
                    "company_description",
                    {"text": "Acme makes rockets."},
                    "company_profile",
                    "about",
                    "Acme makes rockets.",
                ),
                (
                    "product",
                    {"name": "Roadrunner", "description": "A rocket"},
                    "products",
                    "products",
                    "Roadrunner",
                ),
                (
                    "leader",
                    {"name": "Wile E. Coyote", "title": "CEO"},
                    "leadership",
                    "team",
                    "Wile E. Coyote, CEO",
                ),
            ],
            summary=summary,
        )
        response = await c.get(f"/v1/company-research/{run_id}/dossier", headers=as_(API))

    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == 2
    assert body["overview"][0]["value"]["text"] == "Acme makes rockets."
    assert body["overview"][0]["evidence"][0]["source_url"] == "https://acme.com/about"
    assert body["products"][0]["name"] == "Roadrunner"
    assert body["leadership"][0] == {
        "name": "Wile E. Coyote",
        "title": "CEO",
        "verification": "named_on_company_site",
        "evidence": [{"source_url": "https://acme.com/team", "excerpt": "Wile E. Coyote, CEO"}],
    }
    coverage = body["coverage"]
    assert coverage["overview"]["status"] == "found_verified"
    assert coverage["leadership"]["status"] == "found_verified"
    # A careers page was read and stated nothing: unknown, not "not hiring".
    assert coverage["hiring"]["status"] == "not_found"
    assert coverage["engineering"]["status"] == "collection_failed"
    assert coverage["job_openings"]["status"] == "not_researched"
    assert coverage["hiring"]["fresh_until"] is not None
    assert body["hiring"]["careers_pages"] == ["https://acme.com/careers"]
    # Generic failure text only - never the stored provider message.
    assert body["partial_failures"] == [
        {
            "stage": "extraction:engineering",
            "code": "provider_failure",
            "message": "a page could not be read by the extraction model",
        }
    ]
    assert "400" not in json.dumps(body["partial_failures"])
    usage = {u["provider"]: u for u in body["usage"]}
    assert usage["llm"]["requests"] == 5 and usage["llm"]["source"] == "provider_budget"
    assert usage["olostep"]["requests"] == 2
    assert usage["crawler"]["requests"] == 7
    assert "clean_text" not in response.text and "text text" not in response.text


async def test_an_extractor_cut_off_by_the_deadline_is_not_reported_as_nothing_found(
    pool,  # noqa: F811
    db_session,
):
    summary = {
        "stats": {"llm_calls": 2, "usage_source": "provider_budget"},
        "warnings": [
            {
                "code": "deadline_exceeded",
                "message": "overall extraction deadline exceeded; using partial results",
                "extractor": "leadership",
            },
        ],
    }
    async with client() as c:
        run_id = await _completed(
            c, db_session, "dossier-deadline", pages=("home", "about", "team"), summary=summary
        )
        body = (await c.get(f"/v1/company-research/{run_id}/dossier", headers=as_(API))).json()

    assert body["coverage"]["leadership"]["status"] == "collection_failed"
    # The profile extractor finished and stated nothing: that stays a real "not found".
    assert body["coverage"]["overview"]["status"] == "not_found"
    assert body["partial_failures"] == [
        {
            "stage": "extraction:leadership",
            "code": "deadline_exceeded",
            "message": "extraction stopped at its deadline; results are partial",
        }
    ]


async def test_olostep_gap_fill_failures_are_a_partial_failure_with_usage(
    pool,  # noqa: F811
    db_session,
):
    augmentation = {
        **_AUGMENTATION,
        "searches": 1,
        "scrapes": 1,
        "failures": 2,
        "refused": ["robots: https://acme.com/team"],
    }
    async with client() as c:
        run_id = await _completed(c, db_session, "dossier-gap", augmentation=augmentation)
        body = (await c.get(f"/v1/company-research/{run_id}/dossier", headers=as_(API))).json()

    assert body["partial_failures"] == [
        {
            "stage": "augmentation:olostep",
            "code": "gap_fill_failed",
            "message": "2 outside web lookups failed",
        }
    ]
    usage = {u["provider"]: u for u in body["usage"]}["olostep"]
    assert (usage["failures"], usage["searches"], usage["scrapes"], usage["refused_count"]) == (
        2,
        1,
        1,
        1,
    )
    assert "robots" not in json.dumps(body["partial_failures"])


async def test_olostep_refusals_alone_are_not_a_partial_failure(pool, db_session):  # noqa: F811
    augmentation = {**_AUGMENTATION, "failures": 0, "refused": ["robots: https://acme.com/team"]}
    async with client() as c:
        run_id = await _completed(c, db_session, "dossier-gap-refused", augmentation=augmentation)
        body = (await c.get(f"/v1/company-research/{run_id}/dossier", headers=as_(API))).json()

    assert body["partial_failures"] == []
    usage = {u["provider"]: u for u in body["usage"]}["olostep"]
    assert usage["refused_count"] == 1


async def test_a_clean_olostep_gap_fill_reports_no_failure(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id = await _completed(c, db_session, "dossier-gap-ok")
        body = (await c.get(f"/v1/company-research/{run_id}/dossier", headers=as_(API))).json()

    assert body["partial_failures"] == []
    usage = {u["provider"]: u for u in body["usage"]}["olostep"]
    assert usage["failures"] is None and usage["refused_count"] == 0


async def test_no_board_reason_does_not_name_a_fixed_provider_list():
    from app.domain.research_dossier import openings_coverage

    result = openings_coverage(
        boards=0, ingestion_ran=True, scans_failed=0, openings=0, careers_page_openings=0
    )
    assert result.reason == "no supported job board is linked from the company's site"


async def test_missing_pages_are_not_researched_not_negative(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id = await _completed(c, db_session, "dossier-2", pages=("home",))
        body = (await c.get(f"/v1/company-research/{run_id}/dossier", headers=as_(API))).json()

    assert body["coverage"]["leadership"]["status"] == "not_researched"
    assert "no leadership or team page" in body["coverage"]["leadership"]["reason"]
    assert body["coverage"]["products"]["status"] == "not_researched"
    assert body["coverage"]["overview"]["status"] == "not_found"


async def test_openings_come_from_the_domains_boards_with_availability(
    pool,  # noqa: F811
    db_session,
):
    now = datetime.now(UTC)
    async with client() as c:
        run_id = await _completed(c, db_session, "dossier-3", pages=("home", "careers"))
        await _board(
            db_session,
            "acme.com",
            checked=now,
            complete=now - timedelta(days=1),
            postings=[
                ("Backend Engineer", "open", now),
                ("Old Role", "open", now - timedelta(days=3)),
                ("Filled Role", "closed", now - timedelta(days=9)),
            ],
        )
        await _board(
            db_session, "other.com", checked=now, complete=now, postings=[("X", "open", now)]
        )
        body = (await c.get(f"/v1/company-research/{run_id}/dossier", headers=as_(API))).json()

    hiring = body["hiring"]
    titles = [o["title"] for o in hiring["openings"]]
    assert titles == ["Backend Engineer", "Old Role"]  # closed and other domains excluded
    assert hiring["openings"][0]["availability"] == "listed_in_latest_complete_scan"
    assert hiring["openings"][1]["availability"] == "not_seen_in_latest_scan"
    assert len(hiring["openings"][0]["description_excerpt"]) <= 500
    assert hiring["openings"][0]["country"] == "DE"
    assert hiring["openings"][0]["skills"] == ["Python", "PostgreSQL"]
    assert hiring["openings"][0]["contacts"] == [
        {
            "relation": "reports_to",
            "name": None,
            "title": "Head of Platform",
            "email": None,
            "excerpt": "You will report to our Head of Platform.",
        }
    ]
    assert (hiring["open_postings"], hiring["closed_postings"]) == (2, 1)
    assert body["coverage"]["job_openings"]["status"] == "found_verified"


async def test_dossier_is_owner_only_and_waits_for_completion(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id = await _completed(c, db_session, "dossier-4")
        other = await c.get(f"/v1/company-research/{run_id}/dossier", headers=as_(INTEL))
        pending = (await create(c, API, "dossier-5", domain="beta.com")).json()["id"]
        not_ready = await c.get(f"/v1/company-research/{pending}/dossier", headers=as_(API))
        anonymous = await c.get(f"/v1/company-research/{run_id}/dossier")

    assert (other.status_code, code(other)) == (404, "research_run_not_found")
    assert (not_ready.status_code, code(not_ready)) == (409, "research_results_not_ready")
    assert anonymous.status_code == 401


async def test_fresh_completed_run_is_reused_across_request_ids(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id = await _completed(c, db_session, "fresh-1")
        reused = await create(c, API, "fresh-2", domain="acme.com", max_age_seconds=3600)
        refresh = await create(c, API, "fresh-3", domain="acme.com", max_age_seconds=0)
        # Another caller never gets this caller's run.
        theirs = await create(c, INTEL, "fresh-4", domain="acme.com", max_age_seconds=3600)

    assert reused.status_code == 202
    assert reused.json()["id"] == run_id and reused.json()["reused"] is True
    assert refresh.json()["id"] != run_id and refresh.json()["reused"] is False
    assert theirs.json()["id"] != run_id


async def test_in_flight_run_is_reused_even_by_a_forced_refresh(pool, db_session):  # noqa: F811
    async with client() as c:
        first = (await create(c, API, "flight-1", domain="acme.com", max_age_seconds=0)).json()
        second = (await create(c, API, "flight-2", domain="acme.com", max_age_seconds=0)).json()
        # Without max_age the request_id contract is unchanged: a new run.
        plain = (await create(c, API, "flight-3", domain="acme.com")).json()

    assert second["id"] == first["id"] and second["reused"] is True
    assert plain["id"] != first["id"]
    assert len(pool.jobs) == 2  # only the two new runs were dispatched


async def test_stale_runs_are_not_reused(pool, db_session):  # noqa: F811
    async with client() as c:
        run_id = await _completed(c, db_session, "stale-1")
        await db_session.execute(
            update(ResearchRun)
            .where(ResearchRun.id == uuid.UUID(run_id))
            .values(completed_at=datetime.now(UTC) - timedelta(days=2))
        )
        again = (await create(c, API, "stale-2", domain="acme.com", max_age_seconds=86400)).json()

    assert again["id"] != run_id and again["reused"] is False


async def test_a_site_without_a_board_shows_the_openings_its_careers_page_lists(
    pool,  # noqa: F811
    db_session,
):
    opening = {
        "title": "Backend Engineer",
        "locations": ["Europe / Remote / Full-time"],
        "url": "https://acme.com/careers",
    }
    async with client() as c:
        run_id = await _completed(
            c, db_session, "dossier-careers", pages=("home", "careers"), careers_openings=[opening]
        )
        body = (await c.get(f"/v1/company-research/{run_id}/dossier", headers=as_(API))).json()

    (shown,) = body["hiring"]["openings"]
    assert (shown["title"], shown["provider"], shown["availability"]) == (
        "Backend Engineer",
        "careers_page",
        "listed_on_careers_page",
    )
    assert body["hiring"]["open_postings"] == 1
    assert body["coverage"]["job_openings"]["status"] == "found_verified"
    assert "careers page" in body["coverage"]["job_openings"]["reason"]


async def test_a_category_a_rerun_did_not_produce_comes_from_the_earlier_run(
    pool,  # noqa: F811
    db_session,
):
    description = (
        "company_description",
        {"text": "Acme builds delivery robots."},
        "company_profile",
        "home",
        "Acme builds delivery robots.",
    )
    async with client() as c:
        await _completed(c, db_session, "memory-1", facts=[description])
        rerun_id = await _completed(c, db_session, "memory-2")
        body = (await c.get(f"/v1/company-research/{rerun_id}/dossier", headers=as_(API))).json()

    assert [f["value"]["text"] for f in body["overview"]] == ["Acme builds delivery robots."]
    assert body["overview"][0]["evidence"][0]["source_url"] == "https://acme.com/home"
    assert body["coverage"]["overview"]["status"] == "found_verified"
    assert body["coverage"]["overview"]["reason"].startswith("from research on ")


async def test_categories_still_fresh_are_not_extracted_again(pool, db_session):  # noqa: F811
    description = (
        "company_description",
        {"text": "Acme builds delivery robots."},
        "company_profile",
        "home",
        "Acme builds delivery robots.",
    )
    async with client() as c:
        await _completed(c, db_session, "fresh-1", facts=[description])
    now = datetime.now(UTC) + timedelta(seconds=1)

    fresh = await research_memory.fresh_extractors(
        db_session, caller_service="inroad-api", domain="acme.com", now=now
    )
    stale = await research_memory.fresh_extractors(
        db_session, caller_service="inroad-api", domain="acme.com", now=now + timedelta(days=8)
    )

    assert fresh == frozenset({ExtractorType.COMPANY_PROFILE})
    assert stale == frozenset()


async def test_an_extractor_the_provider_failed_is_not_fresh(pool, db_session):  # noqa: F811
    """infisical.com, 2026-11-05: a Gemini 503 left the profile half read."""
    description = (
        "company_description",
        {"text": "Acme builds delivery robots."},
        "company_profile",
        "home",
        "Acme builds delivery robots.",
    )
    failed = {
        "warnings": [{"code": "provider_failure", "extractor": "company_profile", "message": "503"}]
    }
    async with client() as c:
        await _completed(c, db_session, "failed-1", facts=[description], summary=failed)

    fresh = await research_memory.fresh_extractors(
        db_session,
        caller_service="inroad-api",
        domain="acme.com",
        now=datetime.now(UTC) + timedelta(seconds=1),
    )

    assert fresh == frozenset()
