"""HTTP layer for /v1/company-signals on the real test database (rolled back
per test): request validation, the disabled flags, request_id idempotency,
dispatch failure, run inspection, and the read endpoint's provenance,
dates, computed freshness, invalidation, pagination and bounds."""

from __future__ import annotations

import base64
import json
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import company_signals as signals_api
from app.core.caller_quota import CallerQuota
from app.core.database import get_db
from app.core.service_auth import get_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.db import hn_threads as hn_threads_db
from app.db import signal_ingest as ingest_db
from app.db import signal_lease as lease_db
from app.db import signal_lifecycle as lifecycle_db
from app.db import signal_reads as reads_db
from app.db import signal_run as run_db
from app.domain.budget import FeedBudget, SignalBudget
from app.domain.hn_schedule import PollKind
from app.domain.signal_freshness import currency_bounds
from app.domain.signal_identity import ResolutionStatus
from app.domain.signal_outcomes import CollectionStatus, CollectionVerdict, ProviderOutcome
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY
from app.domain.signals import (
    DatePrecision,
    EventDate,
    EventDateBasis,
    PublishedAt,
    PublishedAtSource,
    SignalProvider,
    SignalType,
)
from app.main import app
from app.services import funding_index, signal_api
from app.services.gdelt_signals import GdeltRequest, GdeltSignalProvider
from app.services.hn_ingest import HnPostRecorder
from app.signals.hn import parse_item, parse_post
from app.signals.hn_claims import thread_event_date
from tests.a03_helpers import Issuer, MemoryRedis, trusted
from tests.hn_helpers import StubMatcher, decision, hn_thread, savepoint_sessions
from tests.signal_db_helpers import (
    ago,
    batch,
    claim,
    fresh_domain,
    item,
    leased,
    new_run,
    observed,
    rows,
)
from tests.test_gdelt_signals import Api, article, ok


class Pool:
    def __init__(self, fail: bool = False) -> None:
        self.jobs: list[tuple] = []
        self.fail = fail

    async def enqueue_job(self, *args, **kwargs):
        if self.fail:
            raise ConnectionError("redis down")
        self.jobs.append((args, kwargs))


@pytest.fixture
def pool(monkeypatch):
    pool = Pool()
    monkeypatch.setattr(signal_api, "get_redis_pool", lambda: pool)
    return pool


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "signal_collection_enabled", True)
    monkeypatch.setattr(settings, "signal_provider_first_party_enabled", True)
    monkeypatch.setattr(settings, "signal_provider_gdelt_enabled", False)


API = Issuer("inroad-api", "k-api")
OTHER = Issuer("inroad-intelligence", "k-intel")
SCOPES = "signals:collect signals:read"


def bearer(issuer: Issuer = API, scope: str = SCOPES) -> dict[str, str]:
    return {"Authorization": f"Bearer {issuer.token(scope)}"}


@pytest.fixture
async def client(db_session, monkeypatch):
    """Authenticated as inroad-api with both signal scopes, quota in memory."""

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_service_auth] = lambda: build_binding(
        trusted(API.entry(), OTHER.entry())
    )
    redis = MemoryRedis()
    app.dependency_overrides[signals_api.get_caller_quota] = lambda: CallerQuota(
        redis, key_prefix="sourcing:signals:quota"
    )
    for name in ("signal_collect_callers", "signal_read_callers"):
        monkeypatch.setattr(settings, name, ["inroad-api", "inroad-intelligence"])
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers=bearer()
        ) as c:
            yield c
    finally:
        app.dependency_overrides.clear()


# --- POST -------------------------------------------------------------------


async def test_requests_are_refused_while_collection_is_disabled(client, pool):
    response = await client.post(
        "/v1/company-signals", json={"domain": "acme.com", "request_id": "r-1"}
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "signal_collection_disabled"
    assert pool.jobs == []


async def test_requests_are_refused_when_every_provider_is_off(client, pool, monkeypatch):
    monkeypatch.setattr(settings, "signal_collection_enabled", True)
    response = await client.post(
        "/v1/company-signals", json={"domain": "acme.com", "request_id": "r-1"}
    )
    assert (response.status_code, response.json()["error"]["code"]) == (
        503,
        "no_signal_providers_enabled",
    )


async def test_a_request_creates_a_pending_run_and_queues_one_job(client, pool, enabled):
    response = await client.post(
        "/v1/company-signals",
        json={"domain": "https://www.Acme.com/about", "request_id": "r-create"},
    )
    assert response.status_code == 202
    body = response.json()
    assert (body["domain"], body["status"], body["attempt"]) == ("acme.com", "pending", 0)
    ((args, kwargs),) = pool.jobs
    assert args == ("collect_company_signals", body["id"])
    assert kwargs == {"_job_id": f"signal-run:{body['id']}"}


async def test_the_same_request_id_returns_the_same_run_without_a_second_job(client, pool, enabled):
    payload = {"domain": "acme.com", "request_id": "r-idem"}
    first = (await client.post("/v1/company-signals", json=payload)).json()
    second = (await client.post("/v1/company-signals", json=payload)).json()
    assert first["id"] == second["id"] and len(pool.jobs) == 1


async def test_a_reused_request_id_for_another_domain_is_a_conflict(client, pool, enabled):
    await client.post("/v1/company-signals", json={"domain": "acme.com", "request_id": "r-x"})
    response = await client.post(
        "/v1/company-signals", json={"domain": "globex.com", "request_id": "r-x"}
    )
    assert (response.status_code, response.json()["error"]["code"]) == (409, "request_id_conflict")


@pytest.mark.parametrize(
    "domain", ["not a domain", "localhost", "-x.com", "127.0.0.1", "8.8.8.8", "10.0.0.1"]
)
async def test_invalid_domains_are_rejected(client, pool, enabled, domain):
    response = await client.post(
        "/v1/company-signals", json={"domain": domain, "request_id": "r-bad"}
    )
    assert (response.status_code, response.json()["error"]["code"]) == (422, "invalid_domain")


async def test_a_failed_enqueue_marks_the_run_dispatch_failed(client, monkeypatch, enabled):
    monkeypatch.setattr(signal_api, "get_redis_pool", lambda: Pool(fail=True))
    response = await client.post(
        "/v1/company-signals", json={"domain": "acme.com", "request_id": "r-dispatch"}
    )
    body = response.json()
    assert (body["status"], body["error"]["code"]) == ("failed", "dispatch_failed")


# --- GET run ----------------------------------------------------------------


async def test_a_run_shows_its_status_and_provider_outcomes(client, pool, enabled, db_session):
    created = (
        await client.post("/v1/company-signals", json={"domain": "acme.com", "request_id": "r-g"})
    ).json()
    pending = (await client.get(f"/v1/company-signals/runs/{created['id']}")).json()
    assert (pending["status"], pending["summary"], pending["error"]) == ("pending", None, None)

    claim_ = await run_db.claim_run(
        db_session, run_id=uuid.UUID(created["id"]), ttl=timedelta(minutes=5)
    )
    assert claim_ is not None
    summary = {
        "schema_version": 1,
        "collection_status": "partial",
        "requests_made": 7,
        "providers": [
            {
                "provider": "first_party",
                "outcome": "succeeded",
                "skip_reason": None,
                "failure_code": None,
                "persistence": "persisted",
                "persist_error": None,
                "duration_ms": 120,
                "stats": {"requests_made": 6},
            },
            {
                "provider": "gdelt",
                "outcome": "failed",
                "skip_reason": None,
                "failure_code": "rate_limited",
                "persistence": "not_attempted",
                "persist_error": None,
                "duration_ms": 3,
                "stats": {"requests_made": 1},
            },
        ],
    }
    await run_db.finish_run(
        db_session,
        claim=claim_,
        verdict=CollectionVerdict(CollectionStatus.PARTIAL),
        summary=summary,
    )
    done = (await client.get(f"/v1/company-signals/runs/{created['id']}")).json()
    assert (done["status"], done["collection_status"], done["attempt"]) == (
        "completed",
        "partial",
        1,
    )
    outcomes = {
        p["provider"]: (p["outcome"], p["failure_code"]) for p in done["summary"]["providers"]
    }
    assert outcomes == {"first_party": ("succeeded", None), "gdelt": ("failed", "rate_limited")}


async def test_an_unknown_run_is_404(client):
    response = await client.get(f"/v1/company-signals/runs/{uuid.uuid4()}")
    assert (response.status_code, response.json()["error"]["code"]) == (404, "signal_run_not_found")


# --- GET signals ------------------------------------------------------------


async def _seed_first_party(
    db,
    domain,
    path,
    *,
    at,
    event_date=None,
    published_day=None,
    title="Acme raises $40M",
    signal_type=SignalType.FUNDING,
):
    source = item(domain, path, at=at, title=title)
    if published_day is not None:
        source = replace(
            source,
            published_at=PublishedAt(
                datetime.combine(published_day, datetime.min.time(), UTC),
                PublishedAtSource.JSON_LD_DATE_PUBLISHED,
            ),
        )
    candidate = claim(source, domain, title=title, signal_type=signal_type)
    if event_date is not None:
        candidate = replace(candidate, event_date=event_date)
    lease = await leased(db, domain)
    await ingest_db.apply_signal_batch(
        db, lease=lease, batch=batch(domain, observed(source, candidate)), release_lease=True
    )


async def _seed_gdelt(db, domain):
    provider = GdeltSignalProvider(
        gate=_OpenGate(),
        transport=Api(ok(article("Acme Robotics raises $40M Series B"))).transport(),
        clock=lambda: datetime.now(UTC),
    )
    result = await provider.collect(
        GdeltRequest(domain=domain, company_site=domain, company_names=("Acme Robotics",)),
        SignalBudget(DEFAULT_SIGNAL_POLICY),
    )
    acquired = await lease_db.acquire_lease(
        db,
        domain=domain,
        provider=SignalProvider.GDELT,
        run_id=await new_run(db, domain),
        duration=timedelta(minutes=5),
    )
    assert acquired.lease is not None
    await ingest_db.apply_signal_batch(db, lease=acquired.lease, batch=result, release_lease=True)


class _OpenGate:
    async def acquire(self, *, remaining_seconds: float) -> None:
        return None

    async def cooldown(self) -> None:
        return None


def _recent_day(days: int) -> date:
    return (datetime.now(UTC) - timedelta(days=days)).date()


async def test_provenance_dates_and_currency_are_reported_separately(client, db_session):
    domain = fresh_domain()
    recent = EventDate(
        _recent_day(5), DatePrecision.DAY, EventDateBasis.EXPLICIT_IN_TEXT, "on that day"
    )
    await _seed_first_party(
        db_session, domain, "news/b", at=ago(2), event_date=recent, published_day=_recent_day(4)
    )
    await _seed_gdelt(db_session, domain)

    body = (await client.get("/v1/company-signals", params={"domain": domain})).json()
    by_provider = {s["provenance"]["provider"]: s for s in body["signals"]}
    first, third = by_provider["first_party"], by_provider["gdelt"]

    assert (first["provenance"]["claim_source"], first["provenance"]["evidence_check"]) == (
        "company_statement",
        "excerpt_in_fetched_page",
    )
    assert (third["provenance"]["claim_source"], third["provenance"]["evidence_check"]) == (
        "third_party_report",
        "provider_metadata_only",
    )
    assert {s["provenance"]["independent_verification"] for s in body["signals"]} == {"unverified"}

    assert first["dates"]["event_date"]["start"] == _recent_day(5).isoformat()
    assert first["dates"]["event_date"]["evidence"] == "on that day"
    assert first["dates"]["published_at"]["source"] == "json_ld_date_published"
    assert first["dates"]["provider_seen_at"] is None
    assert third["dates"]["event_date"] is None and third["dates"]["published_at"] is None
    assert third["dates"]["provider_seen_at"] is not None

    assert (first["currency"]["freshness"], first["currency"]["is_current"]) == ("current", True)
    assert third["currency"]["is_current"] is False
    assert "evidence_not_checked" in third["currency"]["blockers"]

    assert first["source"]["url"].startswith(f"https://{domain}/")
    assert len(first["evidence"]) == 1 and first["evidence"][0]["excerpt_purged"] is False
    assert {c["provider"] for c in body["coverage"]} == {"first_party", "gdelt"}
    # Nothing anywhere claims a verification that did not happen.
    assert '"verified"' not in json.dumps(body)


async def test_a_signal_without_an_event_date_is_not_current(client, db_session):
    domain = fresh_domain()
    await _seed_first_party(db_session, domain, "news/x", at=ago(2), published_day=_recent_day(1))
    (signal,) = (await client.get("/v1/company-signals", params={"domain": domain})).json()[
        "signals"
    ]
    assert signal["dates"]["event_date"] is None
    assert (signal["currency"]["freshness"], signal["currency"]["is_current"]) == (
        "recency_unconfirmed",
        False,
    )


async def test_invalidated_signals_are_hidden_by_default_but_kept(client, db_session):
    domain = fresh_domain()
    await _seed_first_party(db_session, domain, "news/a", at=ago(3))
    await _seed_first_party(db_session, domain, "news/b", at=ago(2))
    default = (await client.get("/v1/company-signals", params={"domain": domain})).json()
    assert len(default["signals"]) == 2
    await lifecycle_db.invalidate_signal(
        db_session, signal_id=uuid.UUID(default["signals"][0]["id"])
    )

    active = (await client.get("/v1/company-signals", params={"domain": domain})).json()
    everything = (
        await client.get(
            "/v1/company-signals", params={"domain": domain, "include_invalidated": "true"}
        )
    ).json()
    assert len(active["signals"]) == 1
    statuses = sorted(s["lifecycle"]["status"] for s in everything["signals"])
    assert statuses == ["active", "invalidated"]
    invalidated = next(
        s for s in everything["signals"] if s["lifecycle"]["status"] == "invalidated"
    )
    assert invalidated["lifecycle"]["invalidation_reason"] == "manual_review"
    assert invalidated["currency"]["is_current"] is False


async def test_keyset_pages_cover_everything_once_in_order(client, db_session):
    domain = fresh_domain()
    for index in range(5):
        await _seed_first_party(db_session, domain, f"news/{index}", at=ago(10 - index))
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        params = {"domain": domain, "limit": 2}
        if cursor:
            params["cursor"] = cursor
        body = (await client.get("/v1/company-signals", params=params)).json()
        pages += 1
        seen.extend(signal["id"] for signal in body["signals"])
        assert len(body["signals"]) <= 2
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert pages == 3 and len(seen) == len(set(seen)) == 5


def _day(days_ago: int, precision: DatePrecision = DatePrecision.DAY, label: str = "") -> EventDate:
    start = _recent_day(days_ago)
    if precision is DatePrecision.MONTH:
        start = start.replace(day=1)
    return EventDate(start, precision, EventDateBasis.EXPLICIT_IN_TEXT, label or "dated")


async def _pages(client, params) -> list[list[dict]]:
    pages, cursor = [], None
    while True:
        body = (
            await client.get(
                "/v1/company-signals", params={**params, **({"cursor": cursor} if cursor else {})}
            )
        ).json()
        pages.append(body["signals"])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages


async def test_current_only_pages_are_full_and_skip_nothing(client, db_session):
    """current_only filters in the query, so the keyset pages over current
    signals only: no short or empty page before the last, nothing skipped."""
    domain = fresh_domain()
    for index in range(9):  # newest last; every third one is current
        current = index % 3 == 0
        await _seed_first_party(
            db_session,
            domain,
            f"news/{index}",
            at=ago(20 - index),
            event_date=_day(3 if current else 400, label=f"s{index}"),
        )
    pages = await _pages(client, {"domain": domain, "limit": 2, "current_only": "true"})
    assert [len(page) for page in pages] == [2, 1]
    assert [s["dates"]["event_date"]["evidence"] for page in pages for s in page] == [
        "s6",
        "s3",
        "s0",
    ]
    assert all(s["currency"]["is_current"] for page in pages for s in page)


_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip


def _months_back(count: int) -> date:
    today = datetime.now(UTC).date()
    index = today.year * 12 + today.month - 1 - count
    return date(index // 12, index % 12 + 1, 1)


async def _seed_hn(db_session, domain: str, month: date) -> None:
    """A Hacker News hiring post for `domain` from `month`'s thread, written
    by the recorder - so it is dated by its thread's month."""
    thread_id = uuid.uuid4().int % 10**8 + 10**8
    name = _MONTH_NAMES[month.month - 1]
    thread = hn_thread(thread_id, f"Ask HN: Who is hiring? ({name} {month.year})")
    posted = datetime(month.year, month.month, 2, 12, tzinfo=UTC)
    payload = {
        "id": thread_id + 1,
        "type": "comment",
        "parent": thread_id,
        "time": int(posted.timestamp()),
        "text": "Acme | Engineer | Remote",
    }
    item = parse_item(json.dumps(payload).encode())
    assert item is not None
    post = parse_post(item, thread_id=thread_id)
    assert post is not None
    recorder = HnPostRecorder(
        matcher=StubMatcher(decision(ResolutionStatus.RESOLVED, domain)),
        sessions=savepoint_sessions(db_session),
    )
    await recorder.record(
        post, thread_event_date(post, thread), FeedBudget(max_requests=1, deadline_seconds=5.0)
    )


async def test_the_current_only_query_matches_the_currency_assessment(client, db_session):
    """Parity between the SQL filter and assess_currency, across every rule:
    window edges per type, precision straddling the edge, future dates,
    scheduled events, implausible publication dates, metadata-only
    evidence and invalidation."""
    domain = fresh_domain()
    cases = [
        ("no-date", None, None, SignalType.FUNDING),
        ("recent", _day(3), None, SignalType.FUNDING),
        ("funding-edge", _day(180), None, SignalType.FUNDING),
        ("funding-past-edge", _day(181), None, SignalType.FUNDING),
        ("hiring-at-120", _day(120), None, SignalType.HIRING_ANNOUNCEMENT),
        ("launch-at-60", _day(60), None, SignalType.PRODUCT_LAUNCH),
        ("launch-at-100", _day(100), None, SignalType.PRODUCT_LAUNCH),
        ("month-straddle", _day(181, DatePrecision.MONTH), None, SignalType.FUNDING),
        ("tomorrow", _day(-1), None, SignalType.FUNDING),
        ("future", _day(-5), None, SignalType.FUNDING),
        ("scheduled", _day(2), _recent_day(10), SignalType.FUNDING),
        ("day-after-publication", _day(9), _recent_day(10), SignalType.FUNDING),
        ("published-in-future", _day(2), _recent_day(-30), SignalType.FUNDING),
        ("published-before", _day(10), _recent_day(2), SignalType.FUNDING),
        ("invalidated", _day(3), None, SignalType.FUNDING),
    ]
    for index, (label, event_date, published_day, kind) in enumerate(cases):
        if event_date is not None:
            event_date = replace(event_date, evidence=label)
        await _seed_first_party(
            db_session,
            domain,
            f"news/{label}",
            at=ago(30 - index),
            event_date=event_date,
            published_day=published_day,
            signal_type=kind,
        )
    await _seed_gdelt(db_session, domain)  # metadata only: never current
    # Dated by their thread's month, with its own 45-day window: two months
    # back is inside the hiring type's 90 days but not inside 45, so the SQL
    # must apply the basis's window to agree.
    for back in (0, 1, 2):
        await _seed_hn(db_session, domain, _months_back(back))
    everything = (
        await client.get("/v1/company-signals", params={"domain": domain, "limit": 100})
    ).json()["signals"]
    invalidated = next(
        s for s in everything if (s["dates"]["event_date"] or {}).get("evidence") == "invalidated"
    )
    await lifecycle_db.invalidate_signal(db_session, signal_id=uuid.UUID(invalidated["id"]))

    everything = (
        await client.get(
            "/v1/company-signals",
            params={"domain": domain, "limit": 100, "include_invalidated": "true"},
        )
    ).json()["signals"]
    filtered = (
        await client.get(
            "/v1/company-signals",
            params={
                "domain": domain,
                "limit": 100,
                "include_invalidated": "true",
                "current_only": "true",
            },
        )
    ).json()["signals"]
    assert len(everything) == len(cases) + 4
    expected = {s["id"] for s in everything if s["currency"]["is_current"]}
    assert {s["id"] for s in filtered} == expected
    # The service re-checks every row in Python, which would hide a SQL
    # filter that lets too much through; so the query is compared on its own.
    by_sql = await reads_db.list_signals(
        db_session,
        domain=domain,
        include_invalidated=True,
        after=None,
        limit=100,
        current=currency_bounds(now=datetime.now(UTC)),
    )
    assert {str(row.id) for row in by_sql} == expected
    hn = [s for s in everything if s["provenance"]["provider"] == "hn_hiring"]
    assert {s["dates"]["event_date"]["basis"] for s in hn} == {"thread_month"}
    assert {s["currency"]["window_days"] for s in hn} == {45}
    labels = {
        s["dates"]["event_date"]["evidence"]
        for s in filtered
        if s["provenance"]["provider"] == "first_party"
    }
    assert labels == {
        "recent",
        "funding-edge",
        "launch-at-60",
        "tomorrow",
        "day-after-publication",
        "published-in-future",
        "published-before",
    }


def _cursor(value) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "params",
    [
        {"domain": "acme.com", "limit": 0},
        {"domain": "acme.com", "limit": 101},
        {"domain": "not a domain"},
        {"domain": "acme.com", "cursor": "%%%"},
        {"domain": "acme.com", "cursor": "eyJ4IjogMX0"},  # valid base64, wrong shape
        {"domain": "acme.com", "cursor": _cursor(["2026-01-01T00:00:00+00:00", 1])},
        {"domain": "acme.com", "cursor": _cursor(["2026-01-01T00:00:00+00:00", ["x"]])},
        {"domain": "acme.com", "cursor": _cursor([1, str(uuid.uuid4())])},
        {"domain": "acme.com", "cursor": _cursor(["9999-12-31T23:59:59-23:59", str(uuid.uuid4())])},
        {"domain": "acme.com", "cursor": _cursor(["0001-01-01T00:00:00+14:00", str(uuid.uuid4())])},
    ],
)
async def test_bad_read_parameters_are_rejected(client, params):
    response = await client.get("/v1/company-signals", params=params)
    assert response.status_code == 422


async def test_an_unknown_domain_reads_as_empty_with_no_coverage(client):
    body = (await client.get("/v1/company-signals", params={"domain": fresh_domain()})).json()
    assert (body["signals"], body["coverage"], body["next_cursor"]) == ([], [], None)


async def test_evidence_shown_is_only_the_current_revisions(client, db_session):
    """A claim seen in two revisions keeps both in history, but the response
    pairs the current revision's dates with the current revision's excerpts."""
    domain = fresh_domain()
    old = item(domain, "news/b", revision="v1", at=ago(5))
    first = claim(old, domain, excerpts=("we raised our $40M Series B (draft)",))
    lease = await leased(db_session, domain)
    await ingest_db.apply_signal_batch(
        db_session, lease=lease, batch=batch(domain, observed(old, first)), release_lease=True
    )
    new = item(domain, "news/b", revision="v2", at=ago(1))
    second = claim(new, domain, excerpts=("we raised our $40M Series B",))
    lease = await leased(db_session, domain)
    await ingest_db.apply_signal_batch(
        db_session, lease=lease, batch=batch(domain, observed(new, second)), release_lease=True
    )
    (signal,) = (await client.get("/v1/company-signals", params={"domain": domain})).json()[
        "signals"
    ]
    assert [e["excerpt"] for e in signal["evidence"]] == ["we raised our $40M Series B"]


async def test_evidence_per_signal_is_bounded_to_the_newest(client, db_session):
    """Re-reading an unchanged revision with different excerpts (a later
    classifier) adds evidence rows; the response shows at most two."""
    domain = fresh_domain()
    page = item(domain, "news/b", at=ago(5))
    for index in range(4):
        candidate = claim(page, domain, excerpts=(f"we raised our $40M Series B ({index})",))
        lease = await leased(db_session, domain)
        await ingest_db.apply_signal_batch(
            db_session,
            lease=lease,
            batch=batch(domain, observed(page, candidate)),
            release_lease=True,
        )
    (signal,) = (await client.get("/v1/company-signals", params={"domain": domain})).json()[
        "signals"
    ]
    stored = await rows(
        db_session,
        "SELECT count(*) AS n FROM sourcing.signal_evidence WHERE signal_id = :s",
        s=uuid.UUID(signal["id"]),
    )
    # (Which two are newest is by created_at - one transaction here, so ties.)
    assert (stored[0].n, len(signal["evidence"])) == (4, 2)


# --- access control ---------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [("post", "/v1/company-signals"), ("get", "/v1/company-signals?domain=acme.com")],
)
async def test_every_route_needs_a_service_token(client, method, path):
    kwargs = {"json": {"domain": "acme.com", "request_id": "r"}} if method == "post" else {}
    response = await getattr(client, method)(path, headers={"Authorization": ""}, **kwargs)
    assert response.status_code == 401


async def test_an_unauthenticated_malformed_body_gets_the_auth_refusal(client):
    response = await client.post(
        "/v1/company-signals", content=b"{not json", headers={"Authorization": ""}
    )
    assert response.status_code == 401


async def test_each_route_needs_its_own_scope(client, enabled, pool):
    read_only = bearer(scope="signals:read")
    collect_only = bearer(scope="signals:collect")
    post = await client.post(
        "/v1/company-signals", json={"domain": "acme.com", "request_id": "r-s"}, headers=read_only
    )
    read = await client.get("/v1/company-signals?domain=acme.com", headers=collect_only)
    assert (post.status_code, post.json()["error"]["code"]) == (403, "insufficient_scope")
    assert (read.status_code, read.json()["error"]["code"]) == (403, "insufficient_scope")


async def test_an_unlisted_service_is_refused(client, enabled, monkeypatch):
    monkeypatch.setattr(settings, "signal_collect_callers", ["inroad-api"])
    response = await client.post(
        "/v1/company-signals",
        json={"domain": "acme.com", "request_id": "r-u"},
        headers=bearer(OTHER),
    )
    assert (response.status_code, response.json()["error"]["code"]) == (
        403,
        "caller_not_authorized",
    )


async def test_runs_belong_to_the_caller(client, enabled, pool, db_session):
    mine = (
        await client.post("/v1/company-signals", json={"domain": "acme.com", "request_id": "same"})
    ).json()
    theirs = (
        await client.post(
            "/v1/company-signals",
            json={"domain": "acme.com", "request_id": "same"},
            headers=bearer(OTHER),
        )
    ).json()

    assert mine["id"] != theirs["id"]  # the same request_id is two runs, one per caller
    assert mine["request_id"] == theirs["request_id"] == "same"  # stored prefix not echoed
    other_reads_mine = await client.get(
        f"/v1/company-signals/runs/{mine['id']}", headers=bearer(OTHER)
    )
    assert (other_reads_mine.status_code, other_reads_mine.json()["error"]["code"]) == (
        404,
        "signal_run_not_found",
    )
    stored = await run_db.get_by_id(db_session, run_id=uuid.UUID(mine["id"]))
    assert stored.request_id == "inroad-api/same"


async def test_the_quota_is_enforced_per_caller(client, enabled, pool, monkeypatch):
    monkeypatch.setattr(settings, "signal_quota_run_requests_per_hour", 1)
    first = await client.post(
        "/v1/company-signals", json={"domain": "acme.com", "request_id": "q-1"}
    )
    second = await client.post(
        "/v1/company-signals", json={"domain": "acme.com", "request_id": "q-2"}
    )
    other = await client.post(
        "/v1/company-signals",
        json={"domain": "acme.com", "request_id": "q-3"},
        headers=bearer(OTHER),
    )
    assert (first.status_code, second.status_code, other.status_code) == (202, 429, 202)


async def test_coverage_reports_the_hn_feed_as_a_feed(client, db_session):
    month = _months_back(0)
    await hn_threads_db.adopt(
        db_session, thread_id=10**9 + 7, month=month, posted_at=datetime.now(UTC)
    )
    started = datetime.now(UTC)
    await hn_threads_db.start_poll(
        db_session, thread_id=10**9 + 7, kind=PollKind.NEW_POSTS, now=started
    )
    await hn_threads_db.finish_poll(
        db_session,
        thread_id=10**9 + 7,
        outcome=ProviderOutcome.SUCCEEDED,
        failure_code=None,
        seen=[],
        closed_at=None,
    )

    body = (await client.get("/v1/company-signals", params={"domain": fresh_domain()})).json()

    (feed,) = body["coverage"]
    assert (feed["provider"], feed["scope"]) == ("hn_hiring", "feed")
    assert feed["last_attempt_outcome"] == "succeeded" and feed["last_failure_code"] is None
    assert feed["last_attempt_at"] is not None and feed["last_usable_at"] is not None
    assert feed["last_complete_at"] is None  # no thread closed yet


# --- the cross-company feed ------------------------------------------------------------


async def _feed_pages(client, *, limit: int, cursor: str | None = None, headers=None):
    """Every feed item from `cursor` on, page by page, and the cursor to resume from."""
    items: list[dict] = []
    while True:
        params = {"limit": limit, **({"cursor": cursor} if cursor else {})}
        body = (await client.get("/v1/company-signals/feed", params=params, headers=headers)).json()
        items += body["items"]
        if not body["items"]:
            return items, body["next_cursor"]
        cursor = body["next_cursor"]


async def test_the_feed_lists_active_signals_across_companies(client, db_session):
    first, second = fresh_domain(), fresh_domain()
    await _seed_first_party(
        db_session, first, "news/a", at=ago(5), event_date=_day(3), title="Acme raises $40M"
    )
    await _seed_hn(db_session, second, _months_back(0))
    await _seed_first_party(db_session, first, "news/old", at=ago(4), title="Acme opens Lisbon")
    invalidated = (
        await client.get("/v1/company-signals", params={"domain": first, "limit": 10})
    ).json()["signals"]
    gone = next(s for s in invalidated if s["title"] == "Acme opens Lisbon")
    await lifecycle_db.invalidate_signal(db_session, signal_id=uuid.UUID(gone["id"]))

    items, _ = await _feed_pages(client, limit=2)
    # One test transaction gives every row the same created_at; the id
    # breaks the tie, so the order between them is not asserted.
    ours = {item["domain"]: item for item in items if item["domain"] in (first, second)}

    assert {(d, item["title"]) for d, item in ours.items()} == {
        (first, "Acme raises $40M"),
        (second, "Acme | Engineer | Remote"),
    }
    funding, hn = ours[first], ours[second]
    assert (funding["signal_type"], funding["provider"], funding["is_current"]) == (
        "funding",
        "first_party",
        True,
    )
    assert funding["excerpt"] and funding["url"].startswith(f"https://{first}/")
    assert (hn["provider"], hn["claim_source"]) == ("hn_hiring", "self_posted_third_party_site")
    assert hn["event_date"]["basis"] == "thread_month" and hn["is_current"] is True
    assert hn["url"].startswith("https://news.ycombinator.com/item?id=")
    assert len({item["signal_id"] for item in items}) == len(items)  # no item twice


async def test_the_feed_resumes_exactly_from_its_cursor(client, db_session):
    domain = fresh_domain()
    _, start = await _feed_pages(client, limit=200)
    await _seed_first_party(db_session, domain, "news/one", at=ago(3), title="One")
    await _seed_first_party(db_session, domain, "news/two", at=ago(2), title="Two")

    items, end = await _feed_pages(client, limit=1, cursor=start)
    assert sorted(item["title"] for item in items) == ["One", "Two"]  # each once, one per page

    empty = (
        await client.get("/v1/company-signals/feed", params={"cursor": end, "limit": 5})
    ).json()
    assert (empty["items"], empty["next_cursor"]) == ([], end)


async def test_the_feed_is_read_by_a_trusted_service_with_the_read_scope(client):
    intelligence = bearer(OTHER, "signals:read")
    ok = await client.get("/v1/company-signals/feed", headers=intelligence)
    assert ok.status_code == 200
    no_scope = await client.get(
        "/v1/company-signals/feed", headers=bearer(OTHER, "signals:collect")
    )
    assert no_scope.json()["error"]["code"] == "insufficient_scope"


async def test_the_feed_rereads_from_a_time(client, db_session):
    domain = fresh_domain()
    await _seed_first_party(db_session, domain, "news/one", at=ago(3), title="One")
    since = datetime.now(UTC) - timedelta(minutes=5)
    first = await client.get("/v1/company-signals/feed", params={"since": since.isoformat()})
    again = await client.get("/v1/company-signals/feed", params={"since": since.isoformat()})
    titles = [i["title"] for i in first.json()["items"] if i["domain"] == domain]
    assert titles == ["One"]
    assert first.json()["items"] == again.json()["items"]  # a window read twice is the same
    later = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
    assert (await client.get("/v1/company-signals/feed", params={"since": later})).json()[
        "items"
    ] == []


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 201},
        {"cursor": "%%%"},
        {"cursor": _cursor(["x", "y"])},
        {"since": "2026-10-01T00:00:00"},
        {"since": "2026-10-01T00:00:00Z", "cursor": _cursor(["2026-10-01T00:00:00Z", "x"])},
    ],
)
async def test_bad_feed_parameters_are_rejected(client, params):
    response = await client.get("/v1/company-signals/feed", params=params)
    assert response.status_code == 422


async def test_funding_rounds_are_read_with_the_signals_read_scope(client, db_session):
    domain = fresh_domain()
    await _seed_first_party(
        db_session, domain, "news/series-b", at=ago(3), title=f"{domain} raises $40M Series B"
    )
    await funding_index.refresh(savepoint_sessions(db_session))

    ok = await client.get("/v1/funding-rounds", headers=bearer(OTHER, "signals:read"))
    assert ok.status_code == 200
    (round_,) = [item for item in ok.json()["items"] if item["domain"] == domain]
    assert (round_["stage"], round_["amount_usd"]) == ("Series B", 40_000_000)
    assert round_["sources"][0]["provider"] == "first_party"
    no_scope = await client.get("/v1/funding-rounds", headers=bearer(OTHER, "signals:collect"))
    assert no_scope.json()["error"]["code"] == "insufficient_scope"


async def test_company_backers_name_the_investors_listing_a_company(client, db_session):
    from app.db import portfolio as portfolio_db
    from app.discovery.portfolio_page import PortfolioEntry

    domain = fresh_domain()
    await portfolio_db.apply_read(
        db_session,
        slug="sarmayacar",
        entries=[PortfolioEntry(name=None, url=f"https://{domain}/", domain=domain)],
        now=datetime.now(UTC),
    )
    response = await client.get(
        "/v1/company-backers",
        params=[("domain", domain), ("domain", "nobody.example")],
        headers=bearer(OTHER, "signals:read"),
    )
    assert response.status_code == 200
    items = {item["domain"]: item["backers"] for item in response.json()["items"]}
    assert [b["name"] for b in items[domain]] == ["Sarmayacar"]
    assert items["nobody.example"] == []
