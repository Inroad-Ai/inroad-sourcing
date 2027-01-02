"""The admin panel's read-only routes (/admin/v1): who may call them, and that
every query runs on the migrated schema and counts what is there."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from arq.constants import result_key_prefix
from arq.jobs import serialize_result
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.admin_panel import queries, routes
from app.admin_panel.access import READ_LIMITS
from app.core.database import get_db
from app.core.service_auth import get_service_auth
from app.core.service_auth_keys import build_binding
from app.core.settings import settings
from app.db import portfolio as portfolio_db
from app.db import register_discoveries as register_db
from app.db import signal_ingest
from app.domain.job_board import PersistencePolicy
from app.domain.register_discovery import RegisterEntry
from app.main import app
from app.models.domain_job_board import DomainJobBoard
from app.models.hn_hiring_thread import HnHiringThread
from app.models.job_board import JobBoard
from app.models.job_board_scan import JobBoardScan
from app.models.job_posting import JobPosting
from app.models.research_run import ResearchRun
from app.pipelines.people_search.models.people_search import PeopleSearch
from tests.a03_helpers import Issuer, trusted
from tests.signal_db_helpers import batch, claim, item, leased, observed

pytestmark = pytest.mark.asyncio

API = Issuer("inroad-api", "k-api")
ADMIN = Issuer("inroad-admin", "k-admin")
NOW = datetime.now(UTC)
PATHS = [
    "/admin/v1/status",
    "/admin/v1/scheduled-jobs",
    "/admin/v1/jobs",
    "/admin/v1/runs",
    "/admin/v1/sources",
    "/admin/v1/companies?q=acme",
    "/admin/v1/companies/acme.example",
]


class FakeRedis:
    """The few reads the admin routes make."""

    def __init__(self, values: dict[str, bytes] | None = None) -> None:
        self.values = values or {}
        self.queue: list[tuple[bytes, float]] = []

    async def scan_iter(self, match: str, count: int):
        for key in self.values:
            if key.startswith(match.rstrip("*")):
                yield key.encode()

    async def get(self, key: str) -> bytes | None:
        return self.values.get(key)

    async def mget(self, keys: list[str]) -> list[bytes | None]:
        return [self.values.get(key) for key in keys]

    async def exists(self, key: str) -> int:
        return int(key in self.values)

    async def zrange(self, key: str, start: int, end: int, withscores: bool):
        return self.queue[start : end + 1]

    async def zcard(self, key: str) -> int:
        return len(self.queue)


def _headers(issuer: Issuer = ADMIN, scope: str = "admin:read", **token) -> dict[str, str]:
    return {"Authorization": "Bearer " + issuer.token(scope, **token)}


@pytest.fixture
def redis(monkeypatch) -> FakeRedis:
    fake = FakeRedis()

    async def read_schedule(*args, **kwargs):
        from app.jobs.scheduled import ScheduledJobsOut

        return ScheduledJobsOut(service="inroad-sourcing", queue="test", checked_at=NOW)

    monkeypatch.setattr(routes, "read_scheduled_jobs", read_schedule)
    monkeypatch.setattr(routes, "get_redis_pool", lambda: fake)
    return fake


@pytest.fixture
async def client(db_session, redis):
    app.dependency_overrides[get_service_auth] = lambda: build_binding(
        trusted(API.entry(), ADMIN.entry())
    )
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.clear()


async def _read(client: AsyncClient, path: str) -> dict:
    response = await client.get(path, headers=_headers())
    assert response.status_code == 200, response.text
    return response.json()


async def _lead(db, source: str, key: str, name: str, domain: str | None) -> None:
    await register_db.insert_batch(
        db, [RegisterEntry(source, key, name, "GB", None, None, {}, domain)]
    )


# --- who may call ------------------------------------------------------------------------


async def test_the_checked_paths_are_every_admin_route():
    mounted = {p for p in app.openapi()["paths"] if p.startswith("/admin/")}
    checked = {p.split("?")[0].replace("acme.example", "{domain}") for p in PATHS}
    assert mounted == checked
    assert all(set(app.openapi()["paths"][p]) == {"get"} for p in mounted)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize(
    ("issuer", "scope", "token", "status", "code"),
    [
        (ADMIN, "research:read", {}, 403, "insufficient_scope"),
        (API, "admin:read", {}, 403, "caller_not_authorized"),
        # inroad-api's key cannot speak for inroad-admin, nor sign as it.
        (API, "admin:read", {"subject": "inroad-admin"}, 401, "invalid_service_token"),
        (ADMIN, "admin:read", {"key": API.key}, 401, "invalid_service_token"),
        (ADMIN, "admin:read", {"audience": "inroad-other"}, 401, "invalid_service_token"),
    ],
)
async def test_everyone_else_is_refused(client, path, issuer, scope, token, status, code):
    response = await client.get(path, headers=_headers(issuer, scope, **token))
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)


@pytest.mark.parametrize("path", PATHS)
async def test_a_token_is_required(client, path):
    response = await client.get(path)
    assert (response.status_code, response.json()["error"]["code"]) == (
        401,
        "missing_service_token",
    )


@pytest.mark.parametrize("path", PATHS)
async def test_inroad_admin_may_read(client, path):
    await _read(client, path)


async def test_the_admin_key_opens_no_other_route(client, monkeypatch):
    monkeypatch.setattr(settings, "research_read_callers", ["inroad-api"])
    response = await client.get(
        "/v1/companies/acme.example", headers=_headers(scope="research:read")
    )
    assert response.status_code == 403


async def test_without_configured_keys_the_routes_are_closed(client):
    app.dependency_overrides[get_service_auth] = lambda: None
    response = await client.get("/admin/v1/status", headers=_headers())
    assert response.status_code == 503


# --- read only and bounded ---------------------------------------------------------------


async def test_a_read_cannot_write(db_session):
    await queries.start_read(db_session, READ_LIMITS)
    with pytest.raises(DBAPIError, match="read-only transaction"):
        await db_session.execute(text("DELETE FROM sourcing.register_discoveries"))


async def test_a_slow_read_is_a_503(client, monkeypatch):
    async def slow(db, *args):
        await db.execute(text("SELECT pg_sleep(5)"))

    monkeypatch.setattr(
        "app.admin_panel.access.READ_LIMITS",
        PersistencePolicy(statement_timeout=timedelta(milliseconds=20)),
    )
    monkeypatch.setattr(queries, "run_stats", slow)
    response = await client.get("/admin/v1/runs", headers=_headers())
    assert (response.status_code, response.json()["error"]["code"]) == (503, "admin_read_timeout")


# --- queue and jobs ----------------------------------------------------------------------


async def test_status_shows_the_queue(client, redis):
    queue = settings.arq_queue_name
    redis.queue = [(b"job", (NOW - timedelta(minutes=1)).timestamp() * 1000)]
    redis.values[f"{queue}:health-check"] = b"ok"
    [shown] = (await _read(client, "/admin/v1/status"))["queues"]
    assert (shown["queue"], shown["waiting"], shown["worker_heartbeat"]) == (queue, 1, True)
    assert shown["oldest_waiting_seconds"] >= 60


def _result(job_id: str, function: str, *, success: bool, result, queue: str | None = None):
    at = int(NOW.timestamp() * 1000)
    data = serialize_result(
        function, ("private",), {}, 1, at, success, result, at, at + 1500, job_id,
        queue or settings.arq_queue_name, job_id,
    )  # fmt: skip
    return f"{result_key_prefix}{job_id}", data


async def test_jobs_counts_only_this_services_results(client, redis):
    functions, crons = routes._worker_functions()
    job, cron = sorted(functions)[0], sorted(crons)[0]
    redis.values.update(
        [
            _result("one", job, success=False, result=ValueError("secret text")),
            # A cron's job id is fixed and says nothing about it being a cron.
            _result("fixed-cron-id", cron, success=True, result=None),
            _result("other", job, success=True, result=None, queue="arq:elsewhere"),
            (f"{result_key_prefix}broken", b"not a pickle"),
        ]
    )
    response = await client.get("/admin/v1/jobs", headers=_headers())
    assert "secret text" not in response.text and "private" not in response.text
    body = response.json()
    recent = {row["job_id"]: row for row in body["recent"]}
    assert set(recent) == {"one", "fixed-cron-id"}
    assert recent["one"]["error"] == "ValueError" and not recent["one"]["is_cron"]
    assert recent["fixed-cron-id"]["is_cron"] and recent["one"]["duration_ms"] == 1500
    assert recent["one"]["id"] != recent["fixed-cron-id"]["id"]
    summary = {row["function"]: row for row in body["jobs"]}
    assert set(summary) == functions | {cron}
    assert (summary[job]["runs"], summary[job]["failed"]) == (1, 1)
    assert summary[cron]["last_success_at"] and summary[cron]["last_status"] == "succeeded"


# --- runs, sources and companies ---------------------------------------------------------


async def test_runs_counts_states_and_hides_briefs(client, db_session):
    common = {"caller_service": "inroad-api"}
    db_session.add_all(
        [
            ResearchRun(
                **common, request_id="r1", domain="runzz.example", status="completed",
                started_at=NOW - timedelta(seconds=10), completed_at=NOW,
            ),
            ResearchRun(
                **common, request_id="r2", domain="runzz.example", status="failed",
                error_code="homepage_unreachable",
            ),
            ResearchRun(**common, request_id="r3", domain="runzz.example"),
            PeopleSearch(**common, request_id="p1", brief={"who": "private words"}),
        ]
    )  # fmt: skip
    await db_session.flush()
    response = await client.get("/admin/v1/runs", headers=_headers())
    assert "private words" not in response.text
    tables = {t["table"]: t for t in response.json()["tables"]}
    assert set(tables) == set(queries.RUN_TABLES)
    research = tables["research_runs"]
    assert [research[k] for k in ("total", "succeeded", "failed", "active")] == [3, 1, 1, 1]
    assert research["p50_seconds"] == 10
    assert research["errors"][0]["code"] == "homepage_unreachable"
    assert len(research["recent"]) == 3
    assert tables["people_searches"]["statuses"] == {"pending": 1}


async def test_sources_counts_intakes_and_investor_reads(client, db_session):
    await _lead(db_session, "yc", "a", "Sourcezz", "sourcezz.example")
    await _lead(db_session, "yc", "b", "Sourcezz Two", None)
    await portfolio_db.apply_read(db_session, slug="good", entries=[], now=NOW)
    await portfolio_db.record_failed_read(db_session, slug="bad", outcome="suspect", now=NOW)
    db_session.add(HnHiringThread(thread_id=1, month=date(2026, 12, 1), posted_at=NOW))
    await db_session.flush()
    body = await _read(client, "/admin/v1/sources")
    [register] = body["registers"]
    assert (register["rows"], register["with_domain"], register["unprocessed"]) == (2, 1, 2)
    assert (body["investors"]["investors"], body["investors"]["not_ok"]) == (2, 1)
    assert body["hn_threads"][0]["month"] == "2026-12-01"
    assert [i["table"] for i in body["intakes"]] == [i[0] for i in queries.INTAKES]
    assert body["flags"]["hn_intake_enabled"] is False
    assert {p["name"] for p in body["web_providers"]} >= set(body["web_search_order"])


async def test_sources_lists_web_use_by_day_and_leaves_out_unused_providers(client, redis):
    today = datetime.now(UTC)
    week_ago, too_old = today - timedelta(days=7), today - timedelta(days=30)
    redis.values.update(
        {
            f"web:answered:olostep:{today:%Y%m%d}": b"61",
            f"web:answered:tavily:{week_ago:%Y%m%d}": b"4",
            f"web:answered:olostep:{too_old:%Y%m%d}": b"9",
        }
    )

    body = await _read(client, "/admin/v1/sources")

    assert body["web_usage"] == [
        {"day": str(week_ago.date()), "name": "tavily", "answered": 4},
        {"day": str(today.date()), "name": "olostep", "answered": 61},
    ]


async def _board(db, domain: str, *, jobs: int, scans: int) -> None:
    board = JobBoard(provider="greenhouse", region="us", board_token=domain, board_token_key=domain)
    db.add(board)
    await db.flush()
    db.add(
        DomainJobBoard(
            domain=domain, board_id=board.id, first_discovered_at=NOW, last_discovered_at=NOW,
            discovery_source="careers_page_link",
        )
    )  # fmt: skip
    db.add_all(
        JobPosting(
            board_id=board.id, external_id=str(n), title="Engineer", source_url="https://x.example",
            locations=[], content_hash="h", first_seen_at=NOW, last_seen_at=NOW,
        )
        for n in range(jobs)
    )  # fmt: skip
    db.add_all(
        JobBoardScan(
            board_id=board.id, observed_at=NOW - timedelta(hours=n), completed_at=NOW,
            outcome="complete" if n == 0 else "failed",
        )
        for n in range(scans)
    )  # fmt: skip
    await db.flush()


async def test_company_counts_each_posting_once_and_past_the_list_limits(client, db_session):
    domain = "countzz.example"
    await _lead(db_session, "yc", "a", "Countzz", domain)
    await _lead(db_session, "sec_edgar", "b", "COUNTZZ", "countzz-old.example")
    await _board(db_session, domain, jobs=25, scans=3)
    body = await _read(client, f"/admin/v1/companies/{domain.upper()}")
    assert (body["open_jobs"], body["postings"]["open"], body["postings"]["closed"]) == (25, 25, 0)
    assert body["postings"]["last_scan_outcome"] == "complete"
    assert (body["names"], body["lead_sources"]) == (["Countzz"], ["yc"])
    assert body["conflicting_domains"] == ["countzz-old.example"]


async def test_company_shows_its_signals(client, db_session):
    domain = "signalzz.example"
    source = item(domain)
    await signal_ingest.apply_signal_batch(
        db_session,
        lease=await leased(db_session, domain),
        batch=batch(domain, observed(source, claim(source, domain))),
        release_lease=True,
    )
    body = await _read(client, f"/admin/v1/companies/{domain}")
    assert body["signals"] == 1
    [shown] = body["evidence"]
    assert (shown["signal_type"], shown["lifecycle_status"]) == ("funding", "active")
    assert "quote" not in shown and "description" not in shown


async def test_an_unknown_company_is_empty_not_an_error(client):
    body = await _read(client, "/admin/v1/companies/nobody.example")
    assert (body["names"], body["open_jobs"], body["signals"]) == ([], 0, 0)
    assert all(s["rows"] == 0 and s["last_at"] is None for s in body["sources"])


async def test_companies_by_search_and_by_domain(client, db_session):
    for n in range(3):
        await _lead(db_session, "yc", str(n), f"Listzz {n}", f"listzz{n}.example")
    await _board(db_session, "listzz1.example", jobs=1, scans=1)
    page = await _read(client, "/admin/v1/companies?q=listzz&limit=2")
    assert [c["domain"] for c in page["items"]] == ["listzz0.example", "listzz1.example"]
    assert [c["hiring"] for c in page["items"]] == [False, True]
    rest = await _read(client, f"/admin/v1/companies?q=listzz&cursor={page['next_cursor']}")
    assert [c["domain"] for c in rest["items"]] == ["listzz2.example"]

    named = await _read(client, "/admin/v1/companies?domains=listzz1.example,nobody.example")
    found = {c["domain"]: c for c in named["items"]}
    assert found["listzz1.example"]["names"] == ["Listzz 1"] and found["listzz1.example"]["hiring"]
    assert found["nobody.example"] == {
        "domain": "nobody.example", "names": [], "sources": [], "country": None, "hiring": False,
    }  # fmt: skip


async def test_companies_needs_a_search_or_domains(client):
    response = await client.get("/admin/v1/companies", headers=_headers())
    assert response.status_code == 422


async def test_quotes_in_a_search_are_only_text(client, db_session):
    await _lead(db_session, "yc", "a", "Quotezz", "quotezz.example")
    body = await client.get(
        "/admin/v1/companies", params={"q": "'; DROP TABLE x; -- %"}, headers=_headers()
    )
    assert (body.status_code, body.json()["items"]) == (200, [])
