"""Public company discovery: parsing hits into candidates, resolution and
its namesake guard, budget and cache behavior, the job's flag re-check and
fencing, and the HTTP contract. No network: Olostep is a fake throughout."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest

from app.core.settings import settings
from app.db import company_discovery_run as discovery_db
from app.discovery.company_candidates import (
    build_queries,
    candidate_from_hit,
    name_matches_domain,
    resolve_from_hits,
)
from app.domain.company_discovery import (
    CandidateSource,
    DiscoveryPolicy,
    DiscoveryRequest,
    RejectReason,
    Resolution,
)
from app.domain.olostep import OlostepAuthError, OlostepCallBudget, SearchHit
from app.jobs import discover_companies as job
from app.models.domain_job_board import DomainJobBoard
from app.models.job_board import JobBoard
from app.services import company_discovery_api
from app.services.company_discovery import CompanyDiscoveryService
from tests.test_research_ownership import API, INTEL, as_, client, code, pool  # noqa: F401

pytestmark = pytest.mark.asyncio
ROLES = ("Backend Engineer",)


# --- parsing --------------------------------------------------------------------------


async def test_ats_hits_name_the_employer_and_board():
    c = candidate_from_hit(
        SearchHit(
            "https://boards.greenhouse.io/acme/jobs/123", "Backend Engineer at Acme Robotics"
        ),
        query_index=0,
        roles=ROLES,
    )
    assert c.source is CandidateSource.ATS_BOARD
    assert (c.ats_provider, c.ats_token, c.company_name) == ("greenhouse", "acme", "Acme Robotics")
    assert c.role_titles == ["Backend Engineer"]

    lever = candidate_from_hit(
        SearchHit("https://jobs.lever.co/linear/abc", "Linear - Senior Backend Engineer"),
        query_index=0,
        roles=ROLES,
    )
    assert (lever.company_name, lever.role_titles) == ("Linear", ["Senior Backend Engineer"])


async def test_job_board_titles_and_first_party_careers_pages():
    linkedin = candidate_from_hit(
        SearchHit(
            "https://www.linkedin.com/jobs/view/1",
            "Acme hiring Backend Engineer in Berlin | LinkedIn",
        ),
        query_index=0,
        roles=ROLES,
    )
    assert (linkedin.source, linkedin.company_name) == (CandidateSource.JOB_BOARD, "Acme")
    site = candidate_from_hit(
        SearchHit("https://careers.example.org/jobs/42", "Careers"), query_index=0, roles=ROLES
    )
    assert (site.source, site.domain) == (CandidateSource.COMPANY_SITE, "example.org")


async def test_unidentifiable_irrelevant_and_unsafe_hits_are_rejected():
    def parse(url, title=None):
        return candidate_from_hit(SearchHit(url, title), query_index=0, roles=ROLES)

    assert parse("https://www.indeed.com/q-backend-jobs.html", "Backend Jobs") is (
        RejectReason.UNIDENTIFIED_EMPLOYER
    )
    assert parse("https://boards.greenhouse.io/acme/jobs/1", "Sales Manager at Acme") is (
        RejectReason.IRRELEVANT
    )
    assert parse("https://blog.example.org/post/how-to-hire") is RejectReason.IRRELEVANT
    assert parse("ftp://acme.com/careers") is RejectReason.UNSAFE_DOMAIN
    assert parse("https://10.0.0.1/careers") is RejectReason.UNSAFE_DOMAIN
    assert parse("https://intranet.local/jobs") is RejectReason.UNSAFE_DOMAIN


async def test_name_search_refuses_namesakes():
    assert name_matches_domain("Acme Robotics", "acmerobotics.com")
    assert name_matches_domain("Linear", "linear.app")
    assert not name_matches_domain("Turing", "tier4.jp")
    assert not name_matches_domain("AI Corp", "aiventures.com")  # too short for a prefix
    hits = [SearchHit("https://en.wikipedia.org/wiki/Turing"), SearchHit("https://tier4.jp/")]
    assert resolve_from_hits("Turing", hits) is RejectReason.NAME_DOMAIN_MISMATCH
    assert resolve_from_hits("Turing", [SearchHit("https://www.turing.com/")]) == "turing.com"


async def test_queries_are_deterministic_and_carry_no_free_text():
    request = DiscoveryRequest(
        roles=("Backend Engineer", "Data Engineer"),
        keywords=("Python", "Postgres", "Kafka"),
        locations=("Berlin",),
        remote=True,
    )
    queries = build_queries(request, limit=4)
    assert queries == build_queries(request, limit=4)
    assert len(queries) == 2
    assert queries[0].startswith('"Backend Engineer" Python Postgres (Berlin OR remote)')
    assert "site:jobs.lever.co" in queries[0]


async def test_location_or_remote_is_grouped():
    # Without the parentheses the trailing OR leaks into the site filter and
    # the search returns nothing (seen in production for a remote applicant).
    request = DiscoveryRequest(
        roles=("Software Engineer",),
        keywords=("Agentic AI",),
        locations=("Lahore",),
        remote=True,
    )
    query = build_queries(request, limit=4)[0]
    assert "(Lahore OR remote)" in query
    assert "Lahore OR remote (site" not in query


# --- service --------------------------------------------------------------------------


class FakeSearch:
    def __init__(self, budget: OlostepCallBudget, answers: dict[str, list[SearchHit]]):
        self.budget = budget
        self.answers = answers
        self.queries: list[str] = []

    async def search(self, query: str) -> list[SearchHit]:
        self.budget.reserve()
        self.queries.append(query)
        for needle, hits in self.answers.items():
            if needle in query:
                return hits
        return []


class MemoryCache:
    def __init__(self):
        self.data: dict[str, str] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ttl_seconds):
        self.data[key] = value


def _service(answers, *, calls=8, known=None, cache=None):
    budget = OlostepCallBudget(calls)
    search = FakeSearch(budget, answers)

    async def known_board(provider, token):
        return (known or {}).get((provider, token))

    service = CompanyDiscoveryService(
        search=search, budget=budget, known_board=known_board, cache=cache
    )
    return service, search


_HITS = [
    SearchHit("https://boards.greenhouse.io/acme/jobs/1", "Backend Engineer at Acme"),
    SearchHit("https://boards.greenhouse.io/acme/jobs/2", "Senior Backend Engineer at Acme"),
    SearchHit("https://jobs.lever.co/zeta/1", "Zeta Labs - Backend Engineer"),
    SearchHit("https://jobs.ashbyhq.com/turing/1", "Backend Engineer @ Turing"),
    SearchHit("https://www.indeed.com/jobs", "Backend Engineer Jobs"),
]


async def test_service_resolves_dedupes_and_reports():
    service, search = _service(
        {
            '"Backend Engineer"': _HITS,
            '"Zeta Labs"': [
                SearchHit("https://www.linkedin.com/company/zeta"),
                SearchHit("https://zetalabs.io"),
            ],
            '"Turing"': [SearchHit("https://tier4.jp")],
        },
        known={("greenhouse", "acme"): "acme.com"},
    )
    result = await service.run(DiscoveryRequest(roles=ROLES, exclude_domains=()))

    by_domain = {c.domain: c for c in result.candidates}
    assert set(by_domain) == {"acme.com", "zetalabs.io"}
    acme = by_domain["acme.com"]
    assert acme.resolution is Resolution.KNOWN_BOARD and acme.confidence == "high"
    assert acme.role_titles == ["Backend Engineer", "Senior Backend Engineer"]  # deduplicated
    assert by_domain["zetalabs.io"].resolution is Resolution.NAME_SEARCH
    assert by_domain["zetalabs.io"].confidence == "medium"
    assert result.rejected == {"unidentified_employer": 1, "name_domain_mismatch": 1}
    # 1 query search + 2 name searches (acme resolved without a search).
    assert result.usage.calls == 3 and result.usage.resolution_searches == 2

    stages = [(t["stage"], t.get("kind"), t.get("outcome")) for t in result.timings]
    assert stages == [
        ("search", "query", "live"),
        ("queries", None, None),
        ("search", "resolve", "live"),
        ("search", "resolve", "live"),
        ("resolve", None, None),
    ]
    assert all(t["ms"] >= 0 and t["at_ms"] >= 0 for t in result.timings)


async def test_excluded_domains_and_the_candidate_cap():
    service, _ = _service({'"Backend Engineer"': _HITS}, known={("greenhouse", "acme"): "acme.com"})
    result = await service.run(
        DiscoveryRequest(roles=ROLES, exclude_domains=("acme.com",), max_candidates=1)
    )
    assert "acme.com" not in {c.domain for c in result.candidates}
    assert len(result.candidates) <= 1
    assert result.rejected["excluded"] == 1


async def test_budget_stops_searching_without_failing():
    service, search = _service({'"Backend Engineer"': _HITS}, calls=1)
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert len(search.queries) == 1
    assert result.candidates == []
    assert result.rejected["budget"] >= 1
    assert "budget spent" in result.warnings[0]
    assert "budget_spent" in {t.get("outcome") for t in result.timings}


async def test_cache_hits_spend_no_budget():
    cache = MemoryCache()
    first, _ = _service(
        {'"Backend Engineer"': _HITS}, cache=cache, known={("greenhouse", "acme"): "acme.com"}
    )
    await first.run(DiscoveryRequest(roles=ROLES))
    second, search = _service({}, cache=cache, known={("greenhouse", "acme"): "acme.com"})
    result = await second.run(DiscoveryRequest(roles=ROLES))
    assert search.queries == []
    assert result.usage.calls == 0 and result.usage.cache_hits >= 1
    assert {t["outcome"] for t in result.timings if t["stage"] == "search"} == {"cache_hit"}
    assert "acme.com" in {c.domain for c in result.candidates}


async def test_policy_bounds_query_searches():
    service, search = _service({})
    service._policy = DiscoveryPolicy(max_query_searches=2)
    await service.run(DiscoveryRequest(roles=("A role", "B role", "C role", "D role")))
    assert len(search.queries) == 2


# --- job ------------------------------------------------------------------------------


@pytest.fixture
def sessions(db_session, monkeypatch):
    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr(job, "async_session_factory", factory)
    return db_session


async def _pending(db_session, request_id="d-1"):
    run, _ = await discovery_db.create_or_get_existing(
        db_session,
        caller_service="inroad-api",
        request_id=request_id,
        request={"roles": ["Backend Engineer"], "max_candidates": 5},
    )
    return run


async def test_job_refuses_when_disabled(sessions, monkeypatch):
    monkeypatch.setattr(settings, "company_discovery_enabled", False)
    run = await _pending(sessions)
    await job.discover_companies({}, str(run.id))
    await sessions.refresh(run)
    assert (run.status, run.error_code) == ("failed", "collection_disabled")


async def test_job_completes_with_known_board_resolution(sessions, monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "company_discovery_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", SecretStr("fake"))
    now = datetime.now(UTC)
    board = JobBoard(
        id=uuid.uuid4(),
        provider="greenhouse",
        region="us",
        board_token="acme",
        board_token_key="acme",
    )
    sessions.add(board)
    await sessions.flush()
    sessions.add(
        DomainJobBoard(
            domain="acme.com",
            board_id=board.id,
            first_discovered_at=now,
            last_discovered_at=now,
            discovery_source="careers_page_link",
        )
    )
    await sessions.flush()
    monkeypatch.setattr(
        job, "_client", lambda budget: _Closing(FakeSearch(budget, {'"Backend': _HITS[:1]}))
    )
    run = await _pending(sessions)

    await job.discover_companies({}, str(run.id))

    await sessions.refresh(run)
    assert run.status == "completed"
    assert run.result["candidates"][0]["domain"] == "acme.com"
    assert run.result["candidates"][0]["resolution"] == "known_board"
    assert run.result["usage"]["calls"] == 1
    assert {t["stage"] for t in run.result["timings"]} == {"search", "queries", "resolve"}
    assert company_discovery_api.to_result(run).timings == run.result["timings"]
    assert company_discovery_api.to_result(run).started_at == run.started_at
    # A second delivery of the same job finds nothing to claim.
    await job.discover_companies({}, str(run.id))
    await sessions.refresh(run)
    assert run.attempt == 1


async def test_job_records_provider_refusal(sessions, monkeypatch):
    from pydantic import SecretStr

    class Refusing(FakeSearch):
        async def search(self, query):
            raise OlostepAuthError("http_401")

    monkeypatch.setattr(settings, "company_discovery_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", SecretStr("fake"))
    monkeypatch.setattr(job, "_client", lambda budget: _Closing(Refusing(budget, {})))
    run = await _pending(sessions, "d-2")
    await job.discover_companies({}, str(run.id))
    await sessions.refresh(run)
    assert (run.status, run.error_code) == ("failed", "provider_unavailable")


class _Closing:
    def __init__(self, inner):
        self._inner = inner

    async def search(self, query):
        return await self._inner.search(query)

    async def aclose(self):
        return None


# --- HTTP -----------------------------------------------------------------------------


async def test_api_contract(pool, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "company_discovery_enabled", True)
    monkeypatch.setattr(company_discovery_api, "get_redis_pool", lambda: pool)
    body = {
        "request_id": "m-1",
        "roles": ["Backend Engineer"],
        "keywords": ["Python"],
        "remote": True,
    }
    async with client() as c:
        created = await c.post("/v1/company-discovery", json=body, headers=as_(API))
        again = await c.post("/v1/company-discovery", json=body, headers=as_(API))
        mine = await c.get(f"/v1/company-discovery/{created.json()['id']}", headers=as_(API))
        theirs = await c.get(f"/v1/company-discovery/{created.json()['id']}", headers=as_(INTEL))
        anonymous = await c.post("/v1/company-discovery", json=body)
        identifying = await c.post(
            "/v1/company-discovery",
            json={**body, "request_id": "m-2", "keywords": ["jane.doe@example.com"]},
            headers=as_(API),
        )

    assert created.status_code == 202 and created.json()["status"] == "pending"
    assert again.json()["id"] == created.json()["id"]
    assert mine.status_code == 200
    assert mine.json()["started_at"] is None and mine.json()["timings"] == []
    assert (theirs.status_code, code(theirs)) == (404, "discovery_run_not_found")
    assert anonymous.status_code == 401
    assert identifying.status_code == 422
    assert "jane.doe" not in identifying.text


@pytest.mark.parametrize(
    "value", ["linkedin.com/in/jane-doe", "github.com/janedoe", "(415) 555-0134", "415 555 0134"]
)
async def test_profile_links_and_phone_numbers_are_refused_as_criteria(value):
    from pydantic import ValidationError

    from app.schemas.company_discovery import CompanyDiscoveryRequest

    with pytest.raises(ValidationError):
        CompanyDiscoveryRequest(request_id="r", roles=["Engineer"], keywords=[value])
    assert CompanyDiscoveryRequest(
        request_id="r", roles=["Engineer"], keywords=["Node.js", "CI/CD"]
    )


async def test_api_is_off_by_default(pool, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "company_discovery_enabled", False)
    async with client() as c:
        response = await c.post(
            "/v1/company-discovery",
            json={"request_id": "m-3", "roles": ["Backend Engineer"]},
            headers=as_(API),
        )
    assert (response.status_code, code(response)) == (503, "discovery_disabled")


# --- phase 1 (matching v2) ---------------------------------------------------------


async def test_each_query_takes_the_next_skills():
    request = DiscoveryRequest(
        roles=("Software Engineer", "Backend Engineer", "Frontend Engineer"),
        keywords=("C++", "JavaScript", "TypeScript", "Python", "React"),
        remote=True,
    )
    queries = build_queries(request, limit=4)
    assert queries[0].startswith('"Software Engineer" C++ JavaScript remote')
    assert queries[1].startswith('"Backend Engineer" TypeScript Python remote')
    assert queries[2].startswith('"Frontend Engineer" React C++ remote')


async def test_a_city_only_query_carries_one_skill_and_every_ats_host():
    request = DiscoveryRequest(
        roles=("Backend Engineer", "Python Developer"),
        keywords=("Python", "Django", "FastAPI"),
        locations=("Lahore",),
    )
    queries = build_queries(request, limit=4)
    assert queries[0].startswith('"Backend Engineer" Python Lahore (')
    assert queries[1].startswith('"Python Developer" Django Lahore (')
    assert "site:job-boards.greenhouse.io" in queries[0]


async def test_lever_titles_shown_role_first_are_read_the_right_way_round():
    hit = SearchHit("https://jobs.lever.co/truv/1", "FrontEnd Engineer - Truv by Checkr")
    candidate = candidate_from_hit(hit, query_index=0, roles=("Frontend Engineer",))
    assert candidate.company_name == "Truv by Checkr"
    assert candidate.role_titles == ["FrontEnd Engineer"]


async def test_job_sites_boards_on_an_ats_are_not_employers():
    hit = SearchHit("https://jobs.lever.co/jobgether/1", "Jobgether - Backend Engineer")
    assert candidate_from_hit(hit, query_index=0, roles=ROLES) is RejectReason.AGGREGATOR
    own = SearchHit("https://boards.greenhouse.io/reddit/jobs/1", "Backend Engineer at Reddit")
    assert candidate_from_hit(own, query_index=0, roles=ROLES).company_name == "Reddit"


class SlowSearch(FakeSearch):
    def __init__(self, budget, answers):
        super().__init__(budget, answers)
        self.in_flight = 0
        self.peak = 0

    async def search(self, query):
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        return await super().search(query)


async def test_searches_run_concurrently_within_the_policy_limit():
    budget = OlostepCallBudget(20)
    search = SlowSearch(budget, {})

    async def known_board(provider, token):
        return None

    service = CompanyDiscoveryService(
        search=search,
        budget=budget,
        known_board=known_board,
        policy=DiscoveryPolicy(max_query_searches=6, max_concurrent_searches=3),
    )
    await service.run(DiscoveryRequest(roles=tuple(f"Role {i}" for i in range(6))))
    assert search.peak == 3
    assert len(search.queries) == 6


async def test_names_are_resolved_only_as_far_as_the_cap_needs():
    hits = [
        SearchHit(f"https://jobs.lever.co/rocket{i}/1", f"Rocket{i} - Backend Engineer")
        for i in range(6)
    ]
    answers = {'"Backend Engineer"': hits}
    answers.update({f'"Rocket{i}"': [SearchHit(f"https://rocket{i}.com")] for i in range(6)})
    service, search = _service(answers, calls=20)
    result = await service.run(DiscoveryRequest(roles=ROLES, max_candidates=2))
    assert len(result.candidates) == 2
    assert result.usage.resolution_searches == 2
