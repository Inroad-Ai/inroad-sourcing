"""A-03 on the research routes, and across research and people: what is
refused, in what order, and that a refusal never reaches the quota backend
or the database. Real Ed25519 tokens throughout."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import company_people
from app.api import company_research as research_api
from app.core import redis as redis_module
from app.core import service_auth
from app.core.caller_quota import CallerQuota
from app.core.database import get_db
from app.core.service_auth import get_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.main import app, lifespan
from app.services import research_run as research_run_service
from tests.a03_helpers import BrokenRedis, Issuer, MemoryRedis, trusted

pytestmark = pytest.mark.asyncio

API = Issuer("inroad-api", "k-1")
RUN_ID = uuid.uuid4()


class Tripwire:
    """Fails the test if a refused request reached the database or quota."""

    def __init__(self) -> None:
        self.db = 0
        self.quota = 0

    async def db_session(self):
        self.db += 1
        raise AssertionError("the database was reached before authentication finished")
        yield  # pragma: no cover

    def quota_backend(self):
        self.quota += 1
        raise AssertionError("the quota backend was reached before authentication finished")


class _FakePool:
    async def enqueue_job(self, *args, **kwargs) -> None:
        return None


@pytest.fixture
def research_callers(monkeypatch):
    monkeypatch.setattr(settings, "research_collect_callers", ["inroad-api"])
    monkeypatch.setattr(settings, "research_read_callers", ["inroad-api"])
    monkeypatch.setattr(settings, "people_collect_callers", ["inroad-api"])
    monkeypatch.setattr(settings, "people_read_callers", ["inroad-api"])


@pytest.fixture
def keys():
    """The production verifier, built from configuration the way startup
    builds it."""
    app.dependency_overrides[get_service_auth] = lambda: build_binding(trusted(API.entry()))
    try:
        yield app.dependency_overrides
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def tripwire(keys):
    wire = Tripwire()
    keys[get_db] = wire.db_session
    keys[research_api.get_caller_quota] = wire.quota_backend
    keys[company_people.get_caller_quota] = wire.quota_backend
    return wire


@pytest.fixture
def live(keys, db_session, monkeypatch):
    """Authenticated requests that should succeed: real test database, an
    in-memory quota backend, no Redis enqueue."""
    redis = MemoryRedis()

    async def db():
        yield db_session

    keys[get_db] = db
    keys[research_api.get_caller_quota] = lambda: CallerQuota(
        redis, key_prefix="sourcing:research:quota"
    )
    monkeypatch.setattr(research_run_service, "get_redis_pool", lambda: _FakePool())
    return redis


def client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def code(response) -> str:
    return response.json()["error"]["code"]


async def create(c: AsyncClient, headers=None, body=None):
    return await c.post(
        "/v1/company-research",
        json=body if body is not None else {"domain": "stripe.com", "request_id": "auth-1"},
        headers=headers or {},
    )


# --- no keys configured: production default --------------------------------------------


async def test_without_keys_every_research_route_is_503_before_anything_else(research_callers):
    wire = Tripwire()
    app.dependency_overrides[get_db] = wire.db_session
    app.dependency_overrides[research_api.get_caller_quota] = wire.quota_backend
    service_auth.install_service_auth(None)
    try:
        async with client() as c:
            token = API.token()
            responses = [
                await create(c),
                await create(c, bearer(token)),
                await c.get(f"/v1/company-research/{RUN_ID}", headers=bearer(token)),
                await c.post("/v1/company-research", content=b"{not json"),
            ]
    finally:
        app.dependency_overrides.clear()

    assert [r.status_code for r in responses] == [503, 503, 503, 503]
    assert {code(r) for r in responses} == {"service_auth_unavailable"}
    assert wire.db == wire.quota == 0


# --- refusals happen before quota and database ------------------------------------------


@pytest.mark.parametrize(
    ("headers", "status", "error"),
    [
        ({}, 401, "missing_service_token"),
        ({"Authorization": "Basic abc"}, 401, "invalid_service_token"),
        ({"Authorization": "Bearer"}, 401, "invalid_service_token"),
        ({"Authorization": "Bearer a b"}, 401, "invalid_service_token"),
        ({"Authorization": "Bearer not.a.jwt"}, 401, "invalid_service_token"),
        ({"Authorization": "Bearer " + "x" * 9000}, 401, "invalid_service_token"),
    ],
)
async def test_malformed_bearer_headers_are_refused(
    tripwire, research_callers, headers, status, error
):
    async with client() as c:
        response = await create(c, headers)

    assert (response.status_code, code(response)) == (status, error)
    assert tripwire.db == tripwire.quota == 0


async def test_an_invalid_token_is_401_and_reaches_nothing(tripwire, research_callers):
    async with client() as c:
        expired = API.token(lifetime=timedelta(seconds=-60))
        forged = Issuer("inroad-api", "k-1").token()
        responses = [await create(c, bearer(t)) for t in (expired, forged)]

    assert [(r.status_code, code(r)) for r in responses] == [(401, "invalid_service_token")] * 2
    assert tripwire.db == tripwire.quota == 0


async def test_an_unauthenticated_malformed_body_gets_the_auth_refusal_not_422(
    tripwire, research_callers
):
    async with client() as c:
        response = await c.post("/v1/company-research", content=b"{not json")
        bad_path = await c.get("/v1/company-research/not-a-uuid")

    assert (response.status_code, code(response)) == (401, "missing_service_token")
    assert (bad_path.status_code, code(bad_path)) == (401, "missing_service_token")


async def test_an_empty_allow_list_refuses_every_service(tripwire, monkeypatch):
    monkeypatch.setattr(settings, "research_collect_callers", [])
    async with client() as c:
        response = await create(c, bearer(API.token()))

    assert (response.status_code, code(response)) == (403, "caller_not_authorized")
    assert tripwire.db == tripwire.quota == 0


@pytest.mark.parametrize(
    ("scope", "method", "path"),
    [
        ("research:read", "POST", "/v1/company-research"),
        ("research:collect", "GET", f"/v1/company-research/{RUN_ID}"),
        ("people:collect people:read", "POST", "/v1/company-research"),
        ("people:collect people:read", "GET", f"/v1/company-research/{RUN_ID}"),
        ("research:collect research:read", "POST", "/v1/company-people/runs"),
        ("research:collect research:read", "GET", f"/v1/company-people/runs/{RUN_ID}"),
        ("research:collect research:read", "GET", "/v1/company-people?domain=stripe.com"),
    ],
)
async def test_a_scope_grants_only_its_own_routes(tripwire, research_callers, scope, method, path):
    async with client() as c:
        response = await c.request(
            method,
            path,
            headers=bearer(API.token(scope)),
            json={"domain": "stripe.com", "request_id": "x"} if method == "POST" else None,
        )

    assert (response.status_code, code(response)) == (403, "insufficient_scope")
    assert tripwire.db == tripwire.quota == 0


async def test_a_broken_verifier_authenticates_no_one_and_logs_no_token(research_callers, caplog):
    class Exploding:
        def verify(self, token: str):
            raise RuntimeError(f"key store down while checking {token}")

    binding = build_binding(trusted(API.entry()))
    app.dependency_overrides[get_service_auth] = lambda: type(binding)(Exploding(), binding.policy)
    token = API.token()
    try:
        async with client() as c:
            response = await create(c, bearer(token))
    finally:
        app.dependency_overrides.clear()

    assert (response.status_code, code(response)) == (503, "service_auth_unavailable")
    assert token not in caplog.text
    assert token not in response.text


# --- authenticated requests ---------------------------------------------------------------


async def test_a_valid_collect_token_creates_and_a_read_token_reads(live, research_callers):
    async with client() as c:
        created = await create(c, bearer(API.token("research:collect")))
        run_id = created.json()["id"]
        fetched = await c.get(
            f"/v1/company-research/{run_id}", headers=bearer(API.token("research:read"))
        )

    assert created.status_code == 202
    assert created.json()["domain"] == "stripe.com"
    assert fetched.status_code == 200
    assert fetched.json()["id"] == run_id


async def test_an_authenticated_malformed_body_is_422(live, research_callers):
    async with client() as c:
        response = await c.post(
            "/v1/company-research",
            content=b'{"domain": ""}',
            headers=bearer(API.token()),
        )

    assert (response.status_code, code(response)) == (422, "validation_error")


async def test_the_openapi_contract_still_documents_the_request_body():
    body = app.openapi()["paths"]["/v1/company-research"]["post"]["requestBody"]
    schema = body["content"]["application/json"]["schema"]
    assert body["required"] is True
    assert set(schema["required"]) == {"domain", "request_id"}


# --- quotas ---------------------------------------------------------------------------------


async def test_run_creation_is_capped_per_caller(live, research_callers, monkeypatch):
    monkeypatch.setattr(settings, "research_quota_run_requests_per_hour", 2)
    async with client() as c:
        statuses = [
            (await create(c, bearer(API.token()), {"domain": "stripe.com", "request_id": f"q{i}"}))
            for i in range(3)
        ]

    assert [r.status_code for r in statuses] == [202, 202, 429]
    assert code(statuses[2]) == "quota_exceeded"
    assert statuses[2].json()["error"]["details"]["retry_after_seconds"] >= 1
    assert "sourcing:research:quota:research_run_create:inroad-api" in live.counts


async def test_status_reads_have_their_own_bucket(live, research_callers, monkeypatch):
    monkeypatch.setattr(settings, "research_quota_run_requests_per_hour", 1)
    async with client() as c:
        created = await create(c, bearer(API.token()))
        reads = [
            await c.get(
                f"/v1/company-research/{created.json()['id']}",
                headers=bearer(API.token("research:read")),
            )
            for _ in range(3)
        ]

    assert created.status_code == 202
    assert [r.status_code for r in reads] == [200, 200, 200]


@pytest.mark.parametrize("backend", ["broken", "absent"])
async def test_a_quota_backend_failure_refuses(keys, research_callers, backend):
    wire = Tripwire()
    keys[get_db] = wire.db_session
    keys[research_api.get_caller_quota] = (
        (lambda: CallerQuota(BrokenRedis())) if backend == "broken" else (lambda: None)
    )
    async with client() as c:
        response = await create(c, bearer(API.token()))

    assert (response.status_code, code(response)) == (503, "quota_unavailable")
    assert wire.db == 0


async def test_without_a_redis_pool_the_quota_dependency_is_absent():
    assert redis_module._pool is None
    assert research_api.get_caller_quota() is None


# --- startup --------------------------------------------------------------------------------


async def test_startup_installs_the_binding_only_from_configured_keys(monkeypatch):
    class FakePool:
        async def aclose(self) -> None:
            pass

    async def fake_create_pool(*args, **kwargs):
        return FakePool()

    monkeypatch.setattr(redis_module, "create_pool", fake_create_pool)

    monkeypatch.setattr(settings, "service_auth_trusted_issuers", "")
    async with lifespan(app):
        assert get_service_auth() is None

    monkeypatch.setattr(settings, "service_auth_trusted_issuers", trusted(API.entry()))
    async with lifespan(app):
        binding = get_service_auth()
        assert binding is not None
        assert binding.policy.issuer == "inroad-api"
    assert get_service_auth() is None


async def test_an_authenticated_malformed_run_id_is_422(live, research_callers):
    async with client() as c:
        response = await c.get(
            "/v1/company-research/not-a-uuid", headers=bearer(API.token("research:read"))
        )

    assert (response.status_code, code(response)) == (422, "validation_error")


async def test_repeating_a_request_id_returns_the_same_run(live, research_callers):
    async with client() as c:
        first = await create(c, bearer(API.token()), {"domain": "example.com", "request_id": "r"})
        again = await create(c, bearer(API.token()), {"domain": "example.com", "request_id": "r"})
        other = await create(c, bearer(API.token()), {"domain": "other.com", "request_id": "r"})

    assert (first.status_code, again.status_code) == (202, 202)
    assert again.json()["id"] == first.json()["id"]
    assert (other.status_code, code(other)) == (409, "request_id_conflict")


async def test_an_authenticated_unparseable_body_is_422_not_500(live, research_callers):
    async with client() as c:
        response = await c.post(
            "/v1/company-research",
            content=b"{nope",
            headers={**bearer(API.token()), "Content-Type": "application/json"},
        )

    assert (response.status_code, code(response)) == (422, "validation_error")
    assert "nope" not in response.text
