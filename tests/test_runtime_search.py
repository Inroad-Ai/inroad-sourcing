"""Runtime search: the three tracks, their shared deadline, failure
isolation and merging. No network and no database: the searches are fakes."""

from __future__ import annotations

import asyncio

import pytest

from app.db import runtime_search as db_search
from app.db.runtime_search import IndexMatchRow, RegisterLeadRow
from app.discovery.company_candidates import build_runtime_queries
from app.domain.company_discovery import CandidateSource, DiscoveryRequest
from app.domain.olostep import OlostepCallBudget, OlostepUnavailable, SearchHit
from app.domain.runtime_search import (
    RuntimeSearchPolicy,
    RuntimeSearchRequest,
    SearchTrack,
)
from app.models.register_discovery import RegisterDiscovery
from app.services.runtime_search import RuntimeSearchService
from tests.test_job_index import NOW, _board, _posting

pytestmark = pytest.mark.asyncio

REQUEST = RuntimeSearchRequest(
    roles=("React Developer",), keywords=("react", "typescript"), locations=("Berlin", "Germany")
)


def _row(domain="acme.com", token="acme"):
    return IndexMatchRow(domain, "greenhouse", "us", token, "React Developer", f"https://x/{token}")


class Recorder:
    def __init__(self, rows=(), error=None, delay=0.0):
        self.rows, self.error, self.delay, self.calls = list(rows), error, delay, []

    async def __call__(self, terms, place, limit):
        self.calls.append((terms, place, limit))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.rows


class FakeSearch:
    def __init__(self, budget, hits=(), error=None):
        self.budget, self.hits, self.error, self.queries = budget, list(hits), error, []

    async def search(self, query):
        self.budget.reserve()
        self.queries.append(query)
        if self.error:
            raise self.error
        return self.hits


def _service(index=None, register=None, search="default", budget=None, **policy):
    budget = budget or OlostepCallBudget(6)
    if search == "default":
        search = FakeSearch(budget)
    return RuntimeSearchService(
        index_search=index or Recorder(),
        register_search=register or Recorder(),
        search=search,
        budget=budget,
        policy=RuntimeSearchPolicy(**policy),
    )


async def test_index_search_returns_matching_domains():
    index = Recorder([_row()])
    result = await _service(index=index).search(REQUEST)
    [found] = result.candidates
    assert (found.track, found.domain) == (SearchTrack.INDEX, "acme.com")
    assert found.candidate.ats_provider == "greenhouse"
    assert found.evidence_url == "https://x/acme"
    terms, place, limit = index.calls[0]
    assert terms == ["React Developer", "react", "typescript"]
    assert (place, limit) == ("Berlin", 20)


async def test_web_search_returns_candidates():
    budget = OlostepCallBudget(6)
    hits = [SearchHit("https://boards.greenhouse.io/zeta/jobs/1", "React Developer at Zeta")]
    search = FakeSearch(budget, hits)
    result = await _service(search=search, budget=budget).search(REQUEST)
    [found] = result.candidates
    assert (found.track, found.candidate.ats_token) == (SearchTrack.WEB, "zeta")
    assert all("site:" not in q for q in search.queries)
    assert result.olostep_calls == len(search.queries)


async def test_register_search_returns_leads():
    register = Recorder([RegisterLeadRow("lead.io", "Lead React Ltd", "DE", "sec")])
    result = await _service(register=register).search(REQUEST)
    [found] = result.candidates
    assert (found.track, found.domain, found.company_name) == (
        SearchTrack.REGISTER,
        "lead.io",
        "Lead React Ltd",
    )
    assert found.candidate.source is CandidateSource.COMPANY_SITE
    assert register.calls[0][1] == "Germany"


async def test_timeout_does_not_block():
    slow = Recorder([_row()], delay=5)
    fast = Recorder([RegisterLeadRow("lead.io", "Lead", "DE", "sec")])
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await _service(index=slow, register=fast, timeout_seconds=0.2).search(REQUEST)
    assert loop.time() - start < 2
    assert result.failed_tracks == ["index"]
    assert [c.domain for c in result.candidates] == ["lead.io"]


async def test_track_failure_does_not_kill_others():
    index = Recorder(error=RuntimeError("secret page text"))
    register = Recorder([RegisterLeadRow("lead.io", "Lead", "DE", "sec")])
    result = await _service(index=index, register=register).search(REQUEST)
    assert result.failed_tracks == ["index"]
    assert [c.domain for c in result.candidates] == ["lead.io"]


async def test_a_failed_olostep_search_leaves_the_other_tracks():
    budget = OlostepCallBudget(6)
    search = FakeSearch(budget, error=OlostepUnavailable("boom"))
    result = await _service(index=Recorder([_row()]), search=search, budget=budget).search(REQUEST)
    assert [c.domain for c in result.candidates] == ["acme.com"]


async def test_disabled_skips_olostep():
    index = Recorder([_row()])
    result = await _service(index=index, search=None).search(REQUEST)
    assert [c.domain for c in result.candidates] == ["acme.com"]
    assert result.olostep_calls == 0


async def test_web_search_stays_inside_its_call_cap():
    budget = OlostepCallBudget(1)
    search = FakeSearch(budget)
    await _service(search=search, budget=budget).search(
        RuntimeSearchRequest(roles=("A", "B", "C"), keywords=("x",))
    )
    assert len(search.queries) == 1


async def test_dedup_by_domain():
    index = Recorder([_row("same.com", "a"), _row("same.com", "b")])
    register = Recorder([RegisterLeadRow("same.com", "Same", "DE", "sec")])
    result = await _service(index=index, register=register).search(REQUEST)
    assert [c.domain for c in result.candidates] == ["same.com"]


async def test_no_terms_means_nothing_to_search_for():
    index = Recorder()
    await _service(index=index).search(RuntimeSearchRequest(roles=()))
    assert index.calls[0][0] == []


async def test_runtime_queries_have_no_ats_filter_and_are_deterministic():
    request = DiscoveryRequest(
        roles=("React Developer", "Frontend Engineer"),
        keywords=("react", "typescript", "node", "aws"),
        locations=("Berlin", "Germany"),
    )
    queries = build_runtime_queries(request, limit=3)
    assert queries == build_runtime_queries(request, limit=3)
    assert len(queries) == 3
    assert all("site:" not in q and "Berlin" in q for q in queries)
    assert build_runtime_queries(DiscoveryRequest(roles=()), limit=3) == []


async def test_index_reads_match_title_or_description_of_open_single_owner_boards(db_session):
    acme = await _board(db_session, "rt-acme", ["rt-acme.com"])
    shared = await _board(db_session, "rt-shared", ["rt-one.com", "rt-two.com"])
    await _posting(db_session, acme, "1", "Frontend Engineer", description_text="We use React.")
    await _posting(db_session, acme, "2", "Chef", description_text="Kitchen")
    await _posting(db_session, shared, "1", "React Developer")
    await _posting(db_session, acme, "3", "React Lead", status="closed", closed_at=NOW)
    rows = await db_search.search_job_index(
        db_session, title_terms=["react"], location=None, limit=20
    )
    mine = [r for r in rows if r.domain.startswith("rt-")]
    assert [(r.domain, r.title) for r in mine] == [("rt-acme.com", "Frontend Engineer")]
    assert (
        await db_search.search_job_index(db_session, title_terms=[], location=None, limit=20) == []
    )


async def test_register_reads_need_a_domain_and_a_keyword_and_follow_the_country(db_session):
    def lead(ext, name, country, domain, hint=None):
        return RegisterDiscovery(
            source="rt-test",
            external_id=ext,
            company_name=name,
            country=country,
            industry_hint=hint,
            domain=domain,
        )

    db_session.add_all(
        [
            lead("1", "Reactive GmbH", "Germany", "reactive.de"),
            lead("2", "Reactive Ltd", "Ireland", "reactive.ie"),
            lead("3", "Reactive NoSite", "Germany", None),
            lead("4", "Quiet Co", "Germany", "quiet.de", hint="react consulting"),
            lead("5", "Other Co", "Germany", "other.de"),
        ]
    )
    await db_session.flush()
    rows = await db_search.search_register_leads(
        db_session, keywords=["react"], country="Germany", limit=20
    )
    assert sorted(r.domain for r in rows if r.source == "rt-test") == ["quiet.de", "reactive.de"]
    anywhere = await db_search.search_register_leads(
        db_session, keywords=["react"], country=None, limit=20
    )
    assert "reactive.ie" in [r.domain for r in anywhere]
