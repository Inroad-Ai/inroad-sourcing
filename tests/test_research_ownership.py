"""Caller ownership, caller-scoped retry and research-target validation over
HTTP, with real Ed25519 tokens from two trusted services. The owner of a run
is always the verified token subject."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from app.api import company_research as research_api
from app.core.caller_quota import CallerQuota
from app.core.database import get_db
from app.core.service_auth import get_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.db import research_run as research_run_db
from app.domain.research_outcomes import CLAIM_TTL, MAX_ATTEMPTS, ResearchRunErrorCode
from app.main import app
from app.models.research_run import ResearchRun
from app.services import research_run as research_run_service
from app.utils.domain import research_target
from tests.a03_helpers import Issuer, MemoryRedis, trusted

pytestmark = pytest.mark.asyncio

API = Issuer("inroad-api", "k-api")
INTEL = Issuer("inroad-intelligence", "k-intel")


class Pool:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...], str | None]] = []
        self.fail = False

    async def enqueue_job(self, name: str, *args: Any, _job_id: str | None = None) -> Any:
        if self.fail:
            raise ConnectionError("redis unreachable")
        if any(job_id == _job_id for _, _, job_id in self.jobs):
            return None
        self.jobs.append((name, args, _job_id))
        return object()


@pytest.fixture
def pool(db_session, monkeypatch):
    pool = Pool()

    async def db():
        yield db_session

    app.dependency_overrides[get_service_auth] = lambda: build_binding(
        trusted(API.entry(), INTEL.entry())
    )
    app.dependency_overrides[get_db] = db
    redis = MemoryRedis()
    app.dependency_overrides[research_api.get_caller_quota] = lambda: CallerQuota(
        redis, key_prefix="sourcing:research:quota"
    )
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: pool)
    for name in ("research_collect_callers", "research_read_callers"):
        monkeypatch.setattr(settings, name, ["inroad-api", "inroad-intelligence"])
    try:
        yield pool
    finally:
        app.dependency_overrides.clear()


def client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def as_(issuer: Issuer, scope: str = "research:collect research:read") -> dict[str, str]:
    return {"Authorization": f"Bearer {issuer.token(scope)}"}


def code(response) -> str:
    return response.json()["error"]["code"]


async def create(c, who: Issuer, request_id: str, domain: str = "stripe.com", **extra):
    return await c.post(
        "/v1/company-research",
        json={"domain": domain, "request_id": request_id, **extra},
        headers=as_(who),
    )


async def owner_of(db_session, run_id: str) -> str:
    return await db_session.scalar(
        select(ResearchRun.caller_service).where(ResearchRun.id == uuid.UUID(run_id))
    )


# --- ownership ---------------------------------------------------------------------------


async def test_same_caller_same_request_id_same_domain_is_idempotent(pool, db_session):
    async with client() as c:
        first = await create(c, API, "own-1")
        again = await create(c, API, "own-1", domain="https://www.stripe.com/")

    assert (first.status_code, again.status_code) == (202, 202)
    assert again.json()["id"] == first.json()["id"]
    assert len(pool.jobs) == 1


async def test_same_caller_same_request_id_other_domain_is_a_conflict(pool):
    async with client() as c:
        await create(c, API, "own-2")
        other = await create(c, API, "own-2", domain="other.com")

    assert (other.status_code, code(other)) == (409, "request_id_conflict")
    assert "other.com" not in other.text and "stripe.com" not in other.text


async def test_two_callers_with_the_same_request_id_get_separate_runs(pool, db_session):
    async with client() as c:
        mine = await create(c, API, "shared-id")
        theirs = await create(c, INTEL, "shared-id", domain="other.com")

    assert (mine.status_code, theirs.status_code) == (202, 202)
    assert mine.json()["id"] != theirs.json()["id"]
    assert await owner_of(db_session, mine.json()["id"]) == "inroad-api"
    assert await owner_of(db_session, theirs.json()["id"]) == "inroad-intelligence"
    assert mine.json()["request_id"] == theirs.json()["request_id"] == "shared-id"


async def test_another_callers_run_reads_as_404(pool):
    async with client() as c:
        mine = (await create(c, API, "own-read")).json()["id"]
        theirs = await c.get(f"/v1/company-research/{mine}", headers=as_(INTEL))
        missing = await c.get(f"/v1/company-research/{uuid.uuid4()}", headers=as_(INTEL))
        own = await c.get(f"/v1/company-research/{mine}", headers=as_(API))

    assert (theirs.status_code, code(theirs)) == (404, "research_run_not_found")
    assert theirs.json() == missing.json()  # indistinguishable from absent
    assert own.status_code == 200


async def test_caller_identity_in_the_body_or_headers_is_ignored(pool, db_session):
    async with client() as c:
        response = await c.post(
            "/v1/company-research",
            json={
                "domain": "stripe.com",
                "request_id": "spoof-1",
                "caller_service": "inroad-intelligence",
                "service": "inroad-intelligence",
            },
            headers={
                **as_(API),
                "X-Service-Caller": "inroad-intelligence",
                "X-Forwarded-User": "inroad-intelligence",
            },
        )
        read_by_intel = await c.get(
            f"/v1/company-research/{response.json()['id']}", headers=as_(INTEL)
        )

    assert response.status_code == 202
    assert await owner_of(db_session, response.json()["id"]) == "inroad-api"
    assert read_by_intel.status_code == 404


async def test_a_token_naming_another_service_as_subject_is_refused(pool):
    async with client() as c:
        response = await c.post(
            "/v1/company-research",
            json={"domain": "stripe.com", "request_id": "spoof-2"},
            headers={"Authorization": f"Bearer {API.token(subject='inroad-intelligence')}"},
        )

    assert (response.status_code, code(response)) == (401, "invalid_service_token")


@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer not.a.jwt"}, {"Authorization": "Basic x"}]
)
async def test_missing_or_invalid_tokens_never_reach_ownership(pool, headers):
    async with client() as c:
        response = await c.post(
            "/v1/company-research",
            json={"domain": "stripe.com", "request_id": "noauth"},
            headers=headers,
        )

    assert response.status_code == 401
    assert pool.jobs == []


# --- retry -------------------------------------------------------------------------------


async def _fail(db_session, run_id: str, code: ResearchRunErrorCode, attempts: int = 1) -> None:
    """Drive a run to failed through real claims, `attempts` of them."""
    rid = uuid.UUID(run_id)
    claim = None
    for _ in range(attempts):
        claim = await research_run_db.claim_run(
            db_session, run_id=rid, ttl=CLAIM_TTL, max_attempts=MAX_ATTEMPTS
        )
        assert claim is not None
        if _ < attempts - 1:
            await db_session.execute(
                update(ResearchRun)
                .where(ResearchRun.id == rid)
                .values(claim_expires_at=func.clock_timestamp())
            )
            await db_session.commit()
    assert await research_run_db.fail_run(db_session, claim=claim, code=code)


async def test_a_retryable_failure_is_re_offered_under_the_same_id(pool, db_session):
    async with client() as c:
        run_id = (await create(c, API, "retry-ok")).json()["id"]
        await _fail(db_session, run_id, ResearchRunErrorCode.DEADLINE_EXCEEDED)
        retried = await c.post(f"/v1/company-research/{run_id}/retry", headers=as_(API))

    assert retried.status_code == 202
    body = retried.json()
    assert (body["id"], body["status"], body["error"]) == (run_id, "pending", None)
    assert pool.jobs[-1] == ("research_company", (run_id,), f"research:{run_id}:1")


@pytest.mark.parametrize(
    "failure", [ResearchRunErrorCode.DISCOVERY_FAILED, ResearchRunErrorCode.UNEXPECTED_ERROR]
)
async def test_permanent_failures_are_not_retried(pool, db_session, failure):
    async with client() as c:
        run_id = (await create(c, API, f"retry-{failure.value}")).json()["id"]
        await _fail(db_session, run_id, failure)
        retried = await c.post(f"/v1/company-research/{run_id}/retry", headers=as_(API))

    assert (retried.status_code, code(retried)) == (409, "run_not_retryable")
    assert len(pool.jobs) == 1


async def test_a_run_out_of_attempts_is_not_retried(pool, db_session):
    async with client() as c:
        run_id = (await create(c, API, "retry-exhausted")).json()["id"]
        await _fail(db_session, run_id, ResearchRunErrorCode.ABANDONED, attempts=MAX_ATTEMPTS)
        retried = await c.post(f"/v1/company-research/{run_id}/retry", headers=as_(API))

    assert (retried.status_code, code(retried)) == (409, "run_not_retryable")


async def test_a_completed_run_is_never_resurrected(pool, db_session):
    async with client() as c:
        run_id = (await create(c, API, "retry-completed")).json()["id"]
        claim = await research_run_db.claim_run(
            db_session, run_id=uuid.UUID(run_id), ttl=CLAIM_TTL, max_attempts=MAX_ATTEMPTS
        )
        await research_run_db.complete_run(
            db_session,
            claim=claim,
            discovery_result=None,
            crawl_summary=None,
            extraction_summary=None,
            jobs_summary=None,
        )
        retried = await c.post(f"/v1/company-research/{run_id}/retry", headers=as_(API))

    assert (retried.status_code, code(retried)) == (409, "run_not_retryable")


async def test_retrying_a_live_run_returns_it_without_a_new_job(pool):
    async with client() as c:
        run_id = (await create(c, API, "retry-pending")).json()["id"]
        retried = await c.post(f"/v1/company-research/{run_id}/retry", headers=as_(API))

    assert (retried.status_code, retried.json()["status"]) == (202, "pending")
    assert len(pool.jobs) == 1


async def test_another_callers_run_cannot_be_retried(pool, db_session):
    async with client() as c:
        run_id = (await create(c, API, "retry-cross")).json()["id"]
        await _fail(db_session, run_id, ResearchRunErrorCode.DEADLINE_EXCEEDED)
        retried = await c.post(f"/v1/company-research/{run_id}/retry", headers=as_(INTEL))

    assert (retried.status_code, code(retried)) == (404, "research_run_not_found")
    run = await db_session.scalar(select(ResearchRun).where(ResearchRun.id == uuid.UUID(run_id)))
    await db_session.refresh(run)
    assert run.status == "failed"


async def test_retry_needs_the_collect_scope(pool, db_session):
    async with client() as c:
        run_id = (await create(c, API, "retry-scope")).json()["id"]
        retried = await c.post(
            f"/v1/company-research/{run_id}/retry", headers=as_(API, "research:read")
        )

    assert (retried.status_code, code(retried)) == (403, "insufficient_scope")


async def test_a_retry_whose_enqueue_fails_is_failed_visibly_again(pool, db_session):
    async with client() as c:
        run_id = (await create(c, API, "retry-dispatch")).json()["id"]
        await _fail(db_session, run_id, ResearchRunErrorCode.DEADLINE_EXCEEDED)
        pool.fail = True
        retried = await c.post(f"/v1/company-research/{run_id}/retry", headers=as_(API))

    assert retried.status_code == 202
    assert (retried.json()["status"], retried.json()["error"]["code"]) == (
        "failed",
        "dispatch_failed",
    )


async def test_a_dispatch_failed_run_can_be_retried(pool, db_session):
    pool.fail = True
    async with client() as c:
        created = await create(c, API, "retry-after-dispatch")
        pool.fail = False
        retried = await c.post(
            f"/v1/company-research/{created.json()['id']}/retry", headers=as_(API)
        )

    assert created.json()["error"]["code"] == "dispatch_failed"
    assert retried.json()["status"] == "pending"
    assert len(pool.jobs) == 1


# --- target validation ---------------------------------------------------------------------

REFUSED = [
    "127.0.0.1",
    "10.0.0.1",
    "169.254.169.254",
    "::1",
    "[::1]",
    "http://[::1]/",
    "http://127.0.0.1/admin",
    "localhost",
    "LOCALHOST.",
    "api.localhost",
    "printer.local",
    "metadata.google.internal",
    "router.home.arpa",
    "127.1",
    "0x7f.1",
    "2130706433",
    "user:pass@example.com",
    "https://user:pass@example.com/",
    "ftp://example.com",
    "file:///etc/passwd",
    "example.com:8080",
    "https://example.com:8443/",
    "not a domain",
    "",
    "a" * 300 + ".com",
]
ACCEPTED = {
    "stripe.com": "stripe.com",
    "https://www.Stripe.com/pricing?x=1": "stripe.com",
    "WWW.STRIPE.COM.": "stripe.com",
    "https://stripe.com:443/": "stripe.com",
    "http://stripe.com:80": "stripe.com",
    "stripe.com/careers": "stripe.com",
    "acme.co.uk": "acme.co.uk",
    "example.com": "example.com",
}


@pytest.mark.parametrize("raw", REFUSED)
async def test_unsafe_or_malformed_targets_are_refused_by_the_validator(raw):
    assert research_target(raw) is None


@pytest.mark.parametrize(("raw", "normalized"), ACCEPTED.items())
async def test_public_domains_are_accepted_and_normalized(raw, normalized):
    assert research_target(raw) == normalized


@pytest.mark.parametrize(
    "raw",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "::1",
        "localhost",
        "https://user:pass@example.com/",
    ],
)
async def test_unsafe_targets_get_422_before_any_run_or_job_exists(pool, db_session, raw):
    before = await db_session.scalar(select(func.count()).select_from(ResearchRun))
    async with client() as c:
        response = await create(c, API, f"bad-{uuid.uuid4().hex[:6]}", domain=raw)

    assert (response.status_code, code(response)) == (422, "invalid_domain")
    assert "pass" not in response.text
    assert await db_session.scalar(select(func.count()).select_from(ResearchRun)) == before
    assert pool.jobs == []


async def test_validation_does_not_resolve_dns(pool, monkeypatch):
    import socket

    def no_dns(*args, **kwargs):
        raise AssertionError("research_target must not resolve names")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    async with client() as c:
        response = await create(c, API, "no-dns", domain="a-domain-that-does-not-resolve-yet.com")

    assert response.status_code == 202
