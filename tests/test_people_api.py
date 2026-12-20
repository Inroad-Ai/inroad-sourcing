"""/v1/company-people (PR #8 Stage 5) over HTTP, on real Postgres and Redis.

Two worlds:
- production as it is: A-03 does not exist, so every route, under every
  flag combination, ENV, peer address and header, answers 503
  `service_auth_unavailable` without touching the database, the queue or
  the quota;
- with the test-only A-03 stand-in injected through a dependency
  override: token, caller and scope failures, flags evaluated only after
  authentication, per-caller quotas, dispatch, run-status privacy, and
  the read path's suppression, currency, retention and minimization.

All names are invented."""

from __future__ import annotations

import itertools
import json
import logging
import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api import company_people as api
from app.core.caller_quota import CallerQuota
from app.core.database import get_db
from app.core.service_auth import get_service_auth
from app.core.settings import settings
from app.db import people_run as run_db
from app.db.people_privacy import register_erasure
from app.domain.people import MAX_EXCERPTS_PER_TARGET, AffiliationKind
from app.domain.people_keys import name_key, name_key_form
from app.domain.people_suppression import SuppressionKind, write_key
from app.main import app
from app.services.people_dispatch import JOB_NAME
from tests.people_db_helpers import RING, Card, Page, PeopleHarness
from tests.people_helpers import TEST_KEY_V1, TEST_KEY_V2, TEST_KEY_V3, b64
from tests.service_auth_helpers import COLLECT, READ, TestTokenAuthority, bearer
from tests.test_people_orchestration import new_run
from tests.test_people_retention_db import age

KEYS = f"1:verify:{b64(TEST_KEY_V1)},2:active:{b64(TEST_KEY_V2)}"
PUBLIC_PEER = ("203.0.113.9", 40000)
LOOPBACK = ("127.0.0.1", 40000)
# Every request that names no fresh domain uses this one; the people fixture
# always cleans it, so a mutant that lets a request through leaves nothing.
PROBE = "people-api-probe.test"


# --- fixtures ----------------------------------------------------------------------


@pytest.fixture
async def people(test_database_url):
    engine = create_async_engine(test_database_url)
    harness = PeopleHarness(engine)
    harness.domains.append(PROBE)
    try:
        yield harness
    finally:
        await harness.cleanup()
        await engine.dispose()


@pytest.fixture
async def redis():
    client = Redis.from_url(settings.redis_url)
    prefix = f"test:people-api:{uuid.uuid4().hex}"
    try:
        yield client, prefix
    finally:
        keys = [key async for key in client.scan_iter(f"{prefix}:*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


class Queue:
    def __init__(self, fail: bool = False) -> None:
        self.jobs: list[tuple[str, str, str]] = []
        self.fail = fail

    async def __call__(self, name: str, run_id: str, job_id: str) -> Any:
        if self.fail:
            raise ConnectionError("redis down at enqueue")
        self.jobs.append((name, run_id, job_id))
        return object()


class Touched:
    """Records whether a dependency that must not run was resolved."""

    def __init__(self) -> None:
        self.db = 0
        self.quota = 0


@pytest.fixture
def queue():
    return Queue()


@pytest.fixture
def overrides(people, redis, queue):
    client, prefix = redis

    async def db():
        async with AsyncSession(people.engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[api.get_enqueue] = lambda: queue
    app.dependency_overrides[api.get_caller_quota] = lambda: CallerQuota(client, key_prefix=prefix)
    try:
        yield app.dependency_overrides
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def authority(overrides):
    authority = TestTokenAuthority()
    overrides[get_service_auth] = authority.binding
    return authority


def client(peer: tuple[str, int] = LOOPBACK) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=peer), base_url="http://test")


@pytest.fixture
def flags(monkeypatch):
    def set_flags(collection=True, provider=True, read=True, keys: str | None = KEYS):
        monkeypatch.setattr(settings, "people_collection_enabled", collection)
        monkeypatch.setattr(settings, "people_provider_first_party_enabled", provider)
        monkeypatch.setattr(settings, "people_read_enabled", read)
        monkeypatch.setattr(
            settings, "people_suppression_keys", SecretStr(keys) if keys is not None else None
        )
        monkeypatch.setattr(settings, "people_collect_callers", ["inroad-api"])
        monkeypatch.setattr(settings, "people_read_callers", ["inroad-api", "inroad-intel"])

    set_flags(collection=False, provider=False, read=False, keys=None)
    return set_flags


async def post_run(c: AsyncClient, domain: str, request_id: str | None = None, headers=None):
    return await c.post(
        "/v1/company-people/runs",
        json={"domain": domain, "request_id": request_id or uuid.uuid4().hex},
        headers=headers or {},
    )


async def run_count(people: PeopleHarness, domain: str) -> int:
    return int(
        await people.scalar("SELECT count(*) FROM sourcing.people_runs WHERE domain = :d", d=domain)
    )


def _tampered(token: str) -> str:
    # Always a different last character: overwriting with a fixed "00" left 1 in 256
    # signatures unchanged, so the test failed at random.
    return token[:-1] + ("1" if token.endswith("0") else "0")


def code(response) -> str:
    return response.json()["error"]["code"]


# --- production: no A-03, so nothing gets in ----------------------------------------


ROUTES = [
    ("POST", "/v1/company-people/runs", {"domain": PROBE, "request_id": "r-1"}),
    ("GET", f"/v1/company-people/runs/{uuid.uuid4()}", None),
    ("GET", "/v1/company-people?domain=people-api-probe.test", None),
]
FLAG_COMBOS = list(itertools.product([False, True], repeat=3))


@pytest.mark.parametrize(("collection", "provider", "read"), FLAG_COMBOS)
@pytest.mark.parametrize("peer", [LOOPBACK, ("::1", 1), PUBLIC_PEER])
async def test_without_a03_every_route_is_503_under_every_flag_and_peer(
    collection, provider, read, peer, flags, monkeypatch
):
    flags(collection=collection, provider=provider, read=read)
    touched = Touched()

    async def db():
        touched.db += 1
        yield None

    def quota():
        touched.quota += 1
        return None

    def enqueue():
        raise AssertionError("no enqueue without authentication")

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[api.get_caller_quota] = quota
    app.dependency_overrides[api.get_enqueue] = enqueue
    try:
        async with client(peer) as c:
            for method, path, body in ROUTES:
                for headers in (
                    {},
                    {"Authorization": "Bearer t1.e30.00"},
                    {"X-Forwarded-For": "127.0.0.1", "Forwarded": "for=127.0.0.1"},
                ):
                    response = await c.request(method, path, json=body, headers=headers)
                    assert response.status_code == 503, (method, path)
                    assert response.json() == {
                        "error": {
                            "code": "service_auth_unavailable",
                            "message": "Service authentication is not available.",
                            "details": {},
                        }
                    }
    finally:
        app.dependency_overrides.clear()
    assert touched.db == 0 and touched.quota == 0


@pytest.mark.parametrize("env", ["development", "staging", "production"])
async def test_without_a03_env_grants_nothing(env, flags, monkeypatch, overrides):
    flags()
    monkeypatch.setattr(settings, "env", env)
    async with client(LOOPBACK) as c:
        for method, path, body in ROUTES:
            response = await c.request(method, path, json=body)
            assert (response.status_code, code(response)) == (503, "service_auth_unavailable")


async def test_without_a03_malformed_input_still_gets_the_auth_refusal(flags, overrides):
    flags()
    async with client(PUBLIC_PEER) as c:
        for response in (
            await c.post("/v1/company-people/runs", content=b"{not json"),
            await c.post("/v1/company-people/runs", json={"domain": 1}),
            await c.get("/v1/company-people/runs/not-a-uuid"),
            await c.get("/v1/company-people?limit=999"),
            await c.get("/v1/company-people?domain=people-api-probe.test&cursor=%%%"),
        ):
            assert (response.status_code, code(response)) == (503, "service_auth_unavailable")


async def test_without_a03_no_run_is_created(people, overrides, queue, flags):
    flags()
    domain = people.domain()
    async with client(LOOPBACK) as c:
        response = await post_run(c, domain)
    assert response.status_code == 503
    assert await run_count(people, domain) == 0 and queue.jobs == []


async def test_routes_are_mounted_so_a_probe_sees_a_refusal_not_a_404(overrides):
    async with client(PUBLIC_PEER) as c:
        response = await c.get("/v1/company-people?domain=people-api-probe.test")
    assert response.status_code == 503


# --- with A-03 (test stand-in): authentication ---------------------------------------


@pytest.mark.parametrize(
    ("make_headers", "status", "error"),
    [
        (lambda a: {}, 401, "missing_service_token"),
        (lambda a: {"Authorization": "Basic dXNlcjpwYXNz"}, 401, "invalid_service_token"),
        (lambda a: bearer("garbage"), 401, "invalid_service_token"),
        (lambda a: bearer(_tampered(a.token())), 401, "invalid_service_token"),
        (lambda a: bearer(a.token(key=b"k" * 32)), 401, "invalid_service_token"),
        (lambda a: bearer(a.token(lifetime=timedelta(seconds=-60))), 401, "invalid_service_token"),
        (
            lambda a: bearer(a.token(not_before=a.now + timedelta(minutes=2))),
            401,
            "invalid_service_token",
        ),
        (lambda a: bearer(a.token(audience="inroad-api")), 401, "invalid_service_token"),
        (lambda a: bearer(a.token(issuer="https://evil.test")), 401, "invalid_service_token"),
        (lambda a: bearer(a.token(lifetime=timedelta(days=1))), 401, "invalid_service_token"),
        (lambda a: bearer(a.token(service="inroad-web")), 403, "caller_not_authorized"),
        (lambda a: bearer(a.token(scopes=(READ,))), 403, "insufficient_scope"),
    ],
)
async def test_token_failures_on_create(
    people, authority, flags, queue, make_headers, status, error
):
    flags()
    domain = people.domain()
    async with client() as c:
        response = await post_run(c, domain, headers=make_headers(authority))
    assert (response.status_code, code(response)) == (status, error)
    assert response.json()["error"]["details"] == {}
    assert await run_count(people, domain) == 0 and queue.jobs == []


async def test_a_collect_token_cannot_read_and_a_read_only_caller_cannot_collect(
    authority, flags, monkeypatch
):
    flags()
    async with client() as c:
        read = await c.get(
            "/v1/company-people?domain=people-api-probe.test",
            headers=bearer(authority.token(scopes=(COLLECT,))),
        )
        assert (read.status_code, code(read)) == (403, "insufficient_scope")
        # inroad-intel may read but is not on the collect allow-list.
        collect = await post_run(
            c, PROBE, headers=bearer(authority.token("inroad-intel", (COLLECT, READ)))
        )
        assert (collect.status_code, code(collect)) == (403, "caller_not_authorized")


async def test_an_empty_allow_list_refuses_every_service(authority, flags, monkeypatch):
    flags()
    monkeypatch.setattr(settings, "people_collect_callers", [])
    async with client() as c:
        response = await post_run(c, PROBE, headers=bearer(authority.token()))
    assert (response.status_code, code(response)) == (403, "caller_not_authorized")


async def test_a_broken_verifier_authenticates_no_one(overrides, flags, caplog):
    flags()

    class Exploding:
        def verify(self, token):
            raise RuntimeError(f"key fetch failed for {token}")

    authority = TestTokenAuthority()
    binding = authority.binding()
    overrides[get_service_auth] = lambda: type(binding)(Exploding(), binding.policy)
    token = authority.token()
    async with client() as c:
        response = await post_run(c, PROBE, headers=bearer(token))
    assert (response.status_code, code(response)) == (503, "service_auth_unavailable")
    assert token not in caplog.text


async def test_identity_is_the_token_not_the_network(people, authority, flags):
    flags()
    async with client(PUBLIC_PEER) as c:
        ok = await post_run(c, people.domain(), headers=bearer(authority.token()))
        assert ok.status_code == 202
    async with client(LOOPBACK) as c:
        refused = await post_run(
            c, people.domain(), headers={"X-Forwarded-For": "10.0.0.1", "Forwarded": "for=::1"}
        )
        assert (refused.status_code, code(refused)) == (401, "missing_service_token")


# --- flags only after authentication ------------------------------------------------


@pytest.mark.parametrize(("collection", "provider", "read"), FLAG_COMBOS)
async def test_flags_never_admit_an_unauthenticated_request(
    authority, flags, collection, provider, read
):
    flags(collection=collection, provider=provider, read=read)
    async with client() as c:
        for method, path, body in ROUTES:
            response = await c.request(method, path, json=body)
            assert (response.status_code, code(response)) == (401, "missing_service_token")


@pytest.mark.parametrize(("collection", "provider", "read"), FLAG_COMBOS)
async def test_flags_refuse_authenticated_requests(
    people, authority, flags, queue, collection, provider, read
):
    flags(collection=collection, provider=provider, read=read)
    domain = people.domain()
    headers = bearer(authority.token())
    async with client() as c:
        created = await post_run(c, domain, headers=headers)
        status = await c.get(f"/v1/company-people/runs/{uuid.uuid4()}", headers=headers)
        listing = await c.get(f"/v1/company-people?domain={domain}", headers=headers)
    if not collection:
        expected = (503, "people_collection_disabled")
    elif not provider:
        expected = (503, "no_people_providers_enabled")
    else:
        expected = None
    if expected:
        assert (created.status_code, code(created)) == expected
        assert (status.status_code, code(status)) == expected
        assert await run_count(people, domain) == 0 and queue.jobs == []
    else:
        assert created.status_code == 202
        assert (status.status_code, code(status)) == (404, "people_run_not_found")
    if read:
        assert listing.status_code == 200
    else:
        assert (listing.status_code, code(listing)) == (503, "people_read_disabled")


# --- dispatch ------------------------------------------------------------------------


async def test_create_enqueues_only_the_run_id(people, authority, flags, queue, caplog):
    caplog.set_level(logging.DEBUG)
    flags()
    domain = people.domain()
    async with client() as c:
        response = await post_run(
            c, f"HTTPS://WWW.{domain.upper()}/", "req-1", bearer(authority.token())
        )
    assert response.status_code == 202
    body = response.json()
    assert body["domain"] == domain and body["request_id"] == "req-1"
    assert body["status"] == "pending" and body["error"] is None
    run_id = body["id"]
    assert queue.jobs == [(JOB_NAME, run_id, f"people-run:{run_id}")]
    stored = await people.scalar(
        "SELECT request_id FROM sourcing.people_runs WHERE id = :r", r=run_id
    )
    assert stored == "inroad-api/req-1"  # who asked, for audit
    access = [r for r in caplog.records if r.name == "app.access"]
    assert access and access[-1].extra_fields["service_caller"] == "inroad-api"


async def test_create_is_idempotent_per_caller(people, authority, flags, queue, monkeypatch):
    flags()
    monkeypatch.setattr(settings, "people_collect_callers", ["inroad-api", "inroad-intel"])
    domain = people.domain()
    api_token = bearer(authority.token())
    intel_token = bearer(authority.token("inroad-intel"))
    async with client() as c:
        first = (await post_run(c, domain, "same", api_token)).json()
        again = (await post_run(c, domain, "same", api_token)).json()
        conflict = await post_run(c, people.domain(), "same", api_token)
        other = (await post_run(c, domain, "same", intel_token)).json()
        # Each service sees only its own runs.
        hidden = await c.get(f"/v1/company-people/runs/{first['id']}", headers=intel_token)
    assert first["id"] == again["id"] and len([j for j in queue.jobs if j[1] == first["id"]]) == 1
    assert (conflict.status_code, code(conflict)) == (409, "request_id_conflict")
    assert other["id"] != first["id"]
    assert (hidden.status_code, code(hidden)) == (404, "people_run_not_found")


async def test_a_suppressed_domain_gets_no_run(people, authority, flags, queue):
    flags()
    domain = people.domain()
    await suppress_domain(people, domain)
    async with client() as c:
        response = await post_run(c, domain, headers=bearer(authority.token()))
    assert (response.status_code, code(response)) == (409, "domain_suppressed")
    assert await run_count(people, domain) == 0 and queue.jobs == []


@pytest.mark.parametrize("domain", ["127.0.0.1", "[::1]", "not a domain", "localhost", "a" * 254])
async def test_unusable_domains_are_422(people, authority, flags, queue, domain):
    flags()
    request_id = uuid.uuid4().hex
    try:
        async with client() as c:
            response = await post_run(c, domain, request_id, headers=bearer(authority.token()))
    finally:
        # If a regression lets one through, leave no run behind.
        await people.backdate(
            "DELETE FROM sourcing.people_runs WHERE request_id = :r", r=f"inroad-api/{request_id}"
        )
    assert response.status_code == 422 and queue.jobs == []
    assert domain not in json.dumps(response.json()["error"].get("message", ""))


async def test_an_unparseable_body_is_422_not_500(people, authority, flags, queue):
    flags()
    async with client() as c:
        response = await c.post(
            "/v1/company-people/runs",
            content=b"{nope",
            headers={**bearer(authority.token()), "Content-Type": "application/json"},
        )

    assert (response.status_code, code(response)) == (422, "validation_error")
    assert "nope" not in response.text and queue.jobs == []


async def test_live_runs_are_capped(people, authority, flags, queue, monkeypatch):
    flags()
    monkeypatch.setattr(settings, "people_max_live_runs", 1)
    headers = bearer(authority.token())
    async with client() as c:
        await clear_live_runs(people)
        first = await post_run(c, people.domain(), headers=headers)
        second = await post_run(c, people.domain(), headers=headers)
        # The same request again is not a new run, so the cap does not apply.
        repeat = await post_run(c, first.json()["domain"], first.json()["request_id"], headers)
    assert first.status_code == 202
    assert (second.status_code, code(second)) == (429, "people_capacity_exhausted")
    assert repeat.status_code == 202 and repeat.json()["id"] == first.json()["id"]


async def test_a_failed_enqueue_fails_the_run_visibly(people, authority, flags, overrides, caplog):
    flags()
    overrides[api.get_enqueue] = lambda: Queue(fail=True)
    domain = people.domain()
    async with client() as c:
        response = await post_run(c, domain, headers=bearer(authority.token()))
    body = response.json()
    assert response.status_code == 202 and body["status"] == "failed"
    assert body["error"] == {
        "code": "dispatch_failed",
        "message": "The people job could not be queued.",
    }
    assert "redis down at enqueue" not in caplog.text


async def test_run_status_carries_no_personal_data(people, authority, flags):
    flags()
    domain = people.domain()
    headers = bearer(authority.token())
    async with client() as c:
        run = (await post_run(c, domain, "status-1", headers)).json()
        await people.ingest(domain, [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))])
        status = await c.get(f"/v1/company-people/runs/{run['id']}", headers=headers)
    assert status.status_code == 200
    assert set(status.json()) == {
        "id",
        "request_id",
        "domain",
        "status",
        "collection_status",
        "attempt",
        "created_at",
        "started_at",
        "completed_at",
        "error",
    }
    assert "Jane" not in status.text and "jane@" not in status.text


# --- quotas ---------------------------------------------------------------------------


async def test_quota_is_per_authenticated_service(people, authority, flags, monkeypatch):
    flags()
    monkeypatch.setattr(settings, "people_collect_callers", ["inroad-api", "inroad-intel"])
    monkeypatch.setattr(settings, "people_quota_run_requests_per_hour", 2)
    api_token = bearer(authority.token())
    async with client() as c:
        await clear_live_runs(people)
        monkeypatch.setattr(settings, "people_max_live_runs", 20)
        codes = [
            (await post_run(c, people.domain(), headers=api_token)).status_code for _ in range(3)
        ]
        other = await post_run(c, people.domain(), headers=bearer(authority.token("inroad-intel")))
        limited = await post_run(c, people.domain(), headers=api_token)
    assert codes == [202, 202, 429]
    assert other.status_code == 202
    assert code(limited) == "quota_exceeded"
    assert 1 <= limited.json()["error"]["details"]["retry_after_seconds"] <= 3600


async def test_read_and_status_quotas_are_separate_buckets(people, authority, flags, monkeypatch):
    flags()
    monkeypatch.setattr(settings, "people_quota_read_requests_per_minute", 1)
    headers = bearer(authority.token())
    domain = people.domain()
    async with client() as c:
        assert (
            await c.get(f"/v1/company-people?domain={domain}", headers=headers)
        ).status_code == 200
        second = await c.get(f"/v1/company-people?domain={domain}", headers=headers)
        status = await c.get(f"/v1/company-people/runs/{uuid.uuid4()}", headers=headers)
    assert (second.status_code, code(second)) == (429, "quota_exceeded")
    assert status.status_code == 404


async def test_an_unavailable_quota_backend_refuses(people, authority, flags, overrides, queue):
    flags()
    domain = people.domain()

    class Down:
        async def eval(self, *args):
            raise ConnectionError("redis down")

    for backend in (lambda: CallerQuota(Down(), timeout_seconds=0.05), lambda: None):
        overrides[api.get_caller_quota] = backend
        async with client() as c:
            created = await post_run(c, domain, headers=bearer(authority.token()))
            listing = await c.get(
                f"/v1/company-people?domain={domain}", headers=bearer(authority.token())
            )
        assert (created.status_code, code(created)) == (503, "quota_unavailable")
        assert (listing.status_code, code(listing)) == (503, "quota_unavailable")
    assert await run_count(people, domain) == 0 and queue.jobs == []


# --- reads ----------------------------------------------------------------------------


async def read(c: AsyncClient, authority: TestTokenAuthority, domain: str, **params):
    query = "&".join(f"{k}={v}" for k, v in {"domain": domain, **params}.items())
    return await c.get(
        f"/v1/company-people?{query}", headers=bearer(authority.token(scopes=(READ,)))
    )


async def test_read_serves_current_first_party_observations_only(people, authority, flags, caplog):
    caplog.set_level(logging.DEBUG)
    flags()
    domain = people.domain()
    await people.ingest(
        domain,
        [
            Card(
                "Jane Doe",
                "Chief Executive Officer",
                emails=(f"jane@{domain}",),
                profiles=("https://www.linkedin.com/in/jane-doe-test",),
            ),
            Card("Kofi Mensah", "Chair", kind=AffiliationKind.BOARD),
        ],
        company_emails=(f"press@{domain}",),
    )
    async with client() as c:
        response = await read(c, authority, domain)
    assert response.status_code == 200
    body = response.json()
    names = sorted(p["display_name"] for p in body["people"])
    assert names == ["Jane Doe", "Kofi Mensah"]
    jane = next(p for p in body["people"] if p["display_name"] == "Jane Doe")
    assert jane["listing_status"] == "listed"
    assert jane["affiliations"][0]["roles"][0]["title"] == "Chief Executive Officer"
    assert {c["kind"] for c in jane["channels"]} == {"email", "profile_link"}
    assert all(c["verification"] == "unverified" for c in jane["channels"])
    assert all(c["origin"].startswith("page_") for c in jane["channels"])
    assert [c["value"] for c in body["company_channels"]] == [f"press@{domain}"]
    assert body["notice"].startswith("Observed on the company's own website")
    for evidence in jane["affiliations"][0]["evidence"]:
        assert len(evidence["excerpt"]) <= 300 and evidence["page_url"].startswith(
            f"https://{domain}/"
        )
    # Nothing internal: no identity keys, hashes, HMACs, versions or attestations.
    flat = response.text
    for forbidden in (
        name_key("Jane Doe"),
        "name_key",
        "value_key",
        "title_key",
        "sha256",
        "hmac",
        "key_version",
        "attest",
        "receipt",
        "epoch",
        "vendor",
        '":"verified"',
        "<div",
    ):
        assert forbidden not in flat, forbidden
    app_logs = " ".join(
        f"{r.getMessage()} {getattr(r, 'extra_fields', '')}"
        for r in caplog.records
        if r.name.startswith("app")
    )
    for value in ("Jane", "Mensah", f"jane@{domain}", "linkedin", "press@"):
        assert value not in app_logs


async def test_read_drops_suppressed_people_and_channels_even_if_rows_remain(
    people, authority, flags
):
    """Defense in depth (DESIGN.md 8.2 point 5): suppression rows inserted
    directly, as if the write path had been bypassed, still filter reads."""
    flags()
    domain = people.domain()
    await people.ingest(
        domain,
        [
            Card("Jane Doe", "CEO"),
            Card("Ola Nordmann", "CTO", emails=(f"ola@{domain}",)),
            Card("Mei Chen", "COO", profiles=("https://github.com/mei-chen-test",)),
            Card("Ravi Patel", "CFO"),
            Card("Sara Berg", "VP Sales"),
        ],
        company_emails=(f"press@{domain}", f"info@{domain}"),
    )
    await insert_suppression(people, SuppressionKind.PERSON, (domain, name_key("Jane Doe")))
    await insert_suppression(people, SuppressionKind.EMAIL, (f"ola@{domain}",))
    await insert_suppression(people, SuppressionKind.PROFILE, ("https://github.com/mei-chen-test",))
    # Under the older (verify) key version: still matched.
    await insert_suppression(
        people, SuppressionKind.PERSON_ANY_DOMAIN, (name_key_form("Ravi Patel"),), version=1
    )
    await insert_suppression(people, SuppressionKind.EMAIL, (f"press@{domain}",))
    async with client() as c:
        body = (await read(c, authority, domain)).json()
    assert [p["display_name"] for p in body["people"]] == ["Sara Berg"]
    assert [c["value"] for c in body["company_channels"]] == [f"info@{domain}"]


async def test_read_refuses_when_the_keyring_cannot_cover_the_ledger(people, authority, flags):
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO")])
    await insert_suppression(people, SuppressionKind.PERSON, (domain, name_key("Jane Doe")))
    async with client() as c:
        # Ledger has v2 rows; a keyring that dropped v2 must refuse, not ignore them.
        flags(keys=f"3:active:{b64(TEST_KEY_V3)}")
        missing = await read(c, authority, domain)
        flags(keys=None)
        absent = await read(c, authority, domain)
    for response in (missing, absent):
        assert (response.status_code, code(response)) == (503, "suppression_unavailable")
        assert "Jane" not in response.text


async def test_read_of_a_suppressed_domain_is_refused(people, authority, flags):
    flags()
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO")])
    await suppress_domain(people, domain)
    async with client() as c:
        response = await read(c, authority, domain)
    assert (response.status_code, code(response)) == (409, "domain_suppressed")
    assert "Jane" not in response.text


@pytest.mark.parametrize("interval", ["61 days", "91 days", "400 days"])
async def test_read_never_serves_stale_or_expired_observations(people, authority, flags, interval):
    flags()
    domain = people.domain()
    await people.ingest(
        domain,
        [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))],
        company_emails=(f"press@{domain}",),
    )
    await age(people, domain, interval)
    async with client() as c:
        body = (await read(c, authority, domain)).json()
    assert body["company_channels"] == []
    if interval == "61 days":
        # Affiliation still current (90 d); the 60-day channel window passed.
        assert [p["display_name"] for p in body["people"]] == ["Jane Doe"]
        assert body["people"][0]["channels"] == []
    else:
        assert body["people"] == []


async def test_read_paginates_and_rejects_bad_input(people, authority, flags):
    flags()
    domain = people.domain()
    await people.ingest(domain, [Card(f"Person Number{chr(65 + i)}", "Engineer") for i in range(5)])
    seen: list[str] = []
    async with client() as c:
        cursor = None
        for _ in range(5):
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            body = (await read(c, authority, domain, **params)).json()
            seen += [p["display_name"] for p in body["people"]]
            if cursor is not None:
                assert body["company_channels"] == []
            cursor = body["next_cursor"]
            if cursor is None:
                break
        bad_cursor = await read(c, authority, domain, cursor="bm90LWpzb24")
        bad_limit = await read(c, authority, domain, limit=51)
        bad_domain = await read(c, authority, "10.0.0.1")
    assert len(seen) == 5 and len(set(seen)) == 5
    assert (bad_cursor.status_code, code(bad_cursor)) == (422, "invalid_cursor")
    assert bad_limit.status_code == 422
    assert (bad_domain.status_code, code(bad_domain)) == (422, "invalid_domain")


async def test_there_is_no_search_by_name_email_or_profile():
    paths = {route.path for route in api.router.routes}
    assert paths == {
        "/v1/company-people/runs",
        "/v1/company-people/runs/{run_id}",
        "/v1/company-people",
    }
    listing = next(r for r in api.router.routes if r.path == "/v1/company-people")
    params = {p.name for p in listing.dependant.query_params}
    assert params == {"domain", "limit", "cursor"}
    methods = {m for route in api.router.routes for m in route.methods}
    assert methods == {"GET", "POST"}


# --- read and capacity edges ------------------------------------------------------


async def test_a_suppressed_address_no_longer_current_still_drops_its_person(
    people, authority: TestTokenAuthority, flags
):
    """The address is past the 60-day channel window (so not served) but
    inside retention; its suppression must still remove the person."""
    flags()
    domain = people.domain()
    await people.ingest(domain, [Card("Jane Doe", "CEO", emails=(f"jane@{domain}",))])
    await people.backdate(
        "UPDATE sourcing.contact_channels SET first_observed_at = now() - interval '75 days', "
        "last_observed_at = now() - interval '75 days' WHERE domain = :d",
        d=domain,
    )
    async with client() as c:
        before = (await read(c, authority, domain)).json()
        assert [p["display_name"] for p in before["people"]] == ["Jane Doe"]
        assert before["people"][0]["channels"] == []
        await insert_suppression(people, SuppressionKind.EMAIL, (f"jane@{domain}",))
        after = (await read(c, authority, domain)).json()
    assert after["people"] == []


async def test_evidence_is_bounded_and_newest_first(people, authority, flags):
    flags()
    domain = people.domain()
    for revision in ("r1", "r2", "r3", "r4"):
        await people.ingest(
            domain,
            [Card("Jane Doe", "CEO")],
            pages=[Page(revision=revision, extra_listed=(revision,))],
        )
    count = await people.scalar(
        "SELECT count(*) FROM sourcing.people_evidence e JOIN sourcing.person_affiliations a "
        "ON a.id = e.affiliation_id JOIN sourcing.persons p ON p.id = a.person_id "
        "WHERE p.domain = :d",
        d=domain,
    )
    assert count > MAX_EXCERPTS_PER_TARGET
    async with client() as c:
        body = (await read(c, authority, domain)).json()
    evidence = body["people"][0]["affiliations"][0]["evidence"]
    assert len(evidence) == MAX_EXCERPTS_PER_TARGET
    assert evidence[0]["observed_at"] >= evidence[1]["observed_at"]


async def test_only_pending_and_live_running_runs_count_toward_capacity(people):
    domain = people.domain()
    async with people.session() as db:
        before = await run_db.count_live_runs(db)
    await new_run(people, domain)  # pending
    running = await new_run(people, domain)
    finished = await new_run(people, domain)
    async with people.session() as db:
        for run_id in (running, finished):
            assert await run_db.claim_run(db, run_id=run_id, ttl=timedelta(minutes=10)) is not None
        await db.commit()
    async with people.session() as db:
        assert await run_db.count_live_runs(db) == before + 3
    # One worker died (claim expired), one run finished.
    await people.backdate(
        "UPDATE sourcing.people_runs SET claim_expires_at = now() - interval '1 second' "
        "WHERE id = :r",
        r=running,
    )
    await people.backdate(
        "UPDATE sourcing.people_runs SET status = 'completed', collection_status = 'ok', "
        "completed_at = now() WHERE id = :r",
        r=finished,
    )
    async with people.session() as db:
        assert await run_db.count_live_runs(db) == before + 1


async def test_a_page_is_not_spent_on_people_with_only_expired_observations(
    people, authority, flags
):
    flags()
    domain = people.domain()
    await people.ingest(domain, [Card("Old Person", "CEO")])
    await age(people, domain, "100 days")
    await people.ingest(domain, [Card("New Person", "CTO")])
    async with client() as c:
        body = (await read(c, authority, domain, limit=1)).json()
    assert [p["display_name"] for p in body["people"]] == ["New Person"]
    assert body["next_cursor"] is None


# --- helpers ----------------------------------------------------------------------------


async def suppress_domain(people: PeopleHarness, domain: str) -> None:
    request = await new_request(people)
    await people.backdate(
        "INSERT INTO sourcing.people_suppressions (kind, domain, origin, erasure_request_id) "
        "VALUES ('domain', :d, 'domain_opt_out', :r)",
        d=domain,
        r=request,
    )


async def insert_suppression(
    people: PeopleHarness, kind: SuppressionKind, fields: tuple[str, ...], version: int = 2
) -> None:
    request = await new_request(people)
    key = RING.mac(kind, fields, version=version)
    await people.backdate(
        "INSERT INTO sourcing.people_suppressions "
        "(kind, key_hmac, key_version, subject_id, origin, erasure_request_id) "
        "VALUES (:k, :h, :v, gen_random_uuid(), 'opt_out', :r)",
        k=kind.value,
        h=key,
        v=version,
        r=request,
    )
    assert write_key(kind, fields, RING).key_version == 2


async def new_request(people: PeopleHarness) -> uuid.UUID:
    request = uuid.uuid4()
    people.requests.append(request)
    async with people.session() as db:
        await register_erasure(db, request_id=request, request_ref=f"T-{request.hex[:8]}")
        await db.commit()
    return request


async def clear_live_runs(people: PeopleHarness) -> None:
    """Other tests' pending runs would count against the live-run cap."""
    await people.backdate(
        "UPDATE sourcing.people_runs SET status = 'failed', error_code = 'run_abandoned', "
        "error_message = 'x', completed_at = now() WHERE status IN ('pending', 'running')"
    )
    async with people.engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
