"""Public company discovery: parsing hits into candidates, proving each one
(its posting read from its own board, its domain shown to own that board),
the job index, budget and cache behavior, the job's flag re-check and
fencing, and the HTTP contract. No network: Olostep, the boards and the
pages are fakes throughout."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.ats.normalize import build_job
from app.core.settings import settings
from app.db import company_discovery_run as discovery_db
from app.discovery.company_candidates import (
    build_queries,
    candidate_from_hit,
    name_domains_from_hits,
    name_matches_domain,
)
from app.domain.company_discovery import (
    DEFAULT_DISCOVERY_POLICY,
    Candidate,
    CandidateSource,
    DiscoveryPolicy,
    DiscoveryRequest,
    HitEvidence,
    RejectReason,
    Resolution,
)
from app.domain.job_board import BoardScan, ScanOutcome, ScanReason
from app.domain.olostep import OlostepAuthError, OlostepCallBudget, OlostepUnavailable, SearchHit
from app.domain.runtime_search import RuntimeCandidate, RuntimeSearchResult, SearchTrack
from app.jobs import discover_companies as job
from app.models.domain_job_board import DomainJobBoard
from app.models.job_board import JobBoard
from app.models.job_posting import JobPosting
from app.schemas.company_discovery import DiscoveredCompany, DiscoveredPosting
from app.services import company_discovery_api
from app.services.company_discovery import (
    CompanyDiscoveryService,
    DiscoveryProviderUnavailable,
    _city,
    result_to_dict,
)
from tests.test_research_ownership import API, INTEL, as_, client, code, pool  # noqa: F401

pytestmark = pytest.mark.asyncio
ROLES = ("Backend Engineer",)
NO_WIDE = replace(DEFAULT_DISCOVERY_POLICY, max_wide_searches=0)


@pytest.fixture(autouse=True)
def _no_live_job_search(monkeypatch):
    """It has its own tests (test_live_jobs.py); here it would use the network."""
    monkeypatch.setattr(settings, "live_job_search_enabled", False)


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


async def test_a_greenhouse_embed_link_names_the_board_in_its_query_not_embed():
    # job-boards.greenhouse.io/embed/job_app?for=careem&token=<job>: read as the
    # board "embed" on 2026-11-29, which does not exist, so Careem was dropped.
    c = candidate_from_hit(
        SearchHit(
            "https://job-boards.greenhouse.io/embed/job_app?for=careem&token=4803615101",
            "Job Application for Software Engineer at Careem",
        ),
        query_index=0,
        roles=ROLES,
    )

    assert (c.ats_provider, c.ats_token) == ("greenhouse", "careem")


async def test_an_embed_link_without_a_board_is_not_a_company():
    rejected = candidate_from_hit(
        SearchHit("https://job-boards.greenhouse.io/embed/job_app?token=1", "Software Engineer"),
        query_index=0,
        roles=ROLES,
    )

    assert rejected is RejectReason.UNIDENTIFIED_EMPLOYER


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


async def test_a_name_search_only_offers_domains_that_match_the_name():
    assert name_matches_domain("Acme Robotics", "acmerobotics.com")
    assert name_matches_domain("Linear", "linear.app")
    assert not name_matches_domain("Turing", "tier4.jp")
    assert not name_matches_domain("AI Corp", "aiventures.com")  # too short for a prefix
    hits = [
        SearchHit("https://en.wikipedia.org/wiki/Skyways"),
        SearchHit("https://skywaysonline.pk/"),
        SearchHit("https://tier4.jp/"),
        SearchHit("https://www.skyways.com/"),
    ]
    # Candidates to check, both: the first is a namesake (2026-10-31 baseline).
    assert name_domains_from_hits("Skyways", hits) == ["skywaysonline.pk", "skyways.com"]


async def test_queries_are_deterministic_and_carry_no_free_text():
    request = DiscoveryRequest(
        roles=("Backend Engineer", "Data Engineer"),
        keywords=("Python", "Postgres", "Kafka"),
        locations=("Berlin", "Germany"),
        remote=True,
    )
    queries = build_queries(request, limit=4)
    assert queries == build_queries(request, limit=4)
    assert len(queries) == 2
    assert queries[0].startswith(
        '"Backend Engineer" Python remote (worldwide OR anywhere OR global OR Germany)'
    )
    assert "site:jobs.lever.co" in queries[0]


async def test_place_alternatives_are_grouped():
    # Without the parentheses the trailing OR leaks into the site filter and
    # the search returns nothing (seen in production for a remote applicant).
    request = DiscoveryRequest(
        roles=("Software Engineer",),
        keywords=("Agentic AI",),
        locations=("Lahore", "Pakistan"),
        onsite=True,
    )
    query = build_queries(request, limit=4)[0]
    assert query.startswith('"Software Engineer" (Lahore OR Pakistan) (site:')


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


def _job(external_id, title, *, locations=("Remote",), links=(), description=None):
    return build_job(
        external_id=external_id,
        title=title,
        source_url=f"https://boards.example/{external_id}",
        locations=list(locations),
        description=description,
        link_html=[f'<a href="{link}">x</a>' for link in links],
    )


class FakeBoards:
    """token -> jobs on a complete listing; "fail" for an unreadable board."""

    def __init__(self, boards, *, incomplete=False):
        self.boards = boards
        self.incomplete = incomplete
        self.scanned: list[str] = []

    async def scan_boards(self, refs, prefer=None, search=None):
        now = datetime.now(UTC)
        outcome = ScanOutcome.INCOMPLETE if self.incomplete else ScanOutcome.COMPLETE
        out = {}
        for ref in dict.fromkeys(refs):
            self.scanned.append(ref.token)
            jobs = self.boards.get(ref.token, "fail")
            out[ref] = (
                BoardScan.failed(ref, now, ScanReason.TIMEOUT)
                if jobs == "fail"
                else BoardScan(ref=ref, observed_at=now, outcome=outcome, jobs=jobs)
            )
        return out


class FakePages:
    """board token -> the site its page names; domain -> [(url, html, is_careers)]."""

    def __init__(self, board_sites=None, sites=None, reachable=()):
        self.board_sites = board_sites or {}
        self.sites = sites or {}
        self.reachable = set(reachable)
        self.site_reads: list[str] = []

    async def check_domain_reachable(self, domain):
        return domain in self.reachable

    async def board_page(self, url):
        token = url.rstrip("/").rsplit("/", 1)[-1]
        site = self.board_sites.get(token)
        return f'"publicWebsite":"https://{site}"' if site else "<html></html>"

    async def site_pages(self, domain):
        self.site_reads.append(domain)
        return self.sites.get(domain, [])


def _links(*boards):
    return "".join(f'<a href="https://{board}">Jobs</a>' for board in boards)


def _service(
    answers,
    *,
    calls=8,
    known=None,
    boards=None,
    pages=None,
    cache=None,
    index=None,
    record=None,
    policy=None,
    live_jobs=None,
    on_found=None,
):
    budget = OlostepCallBudget(calls)
    search = FakeSearch(budget, answers)

    async def known_board(provider, token):
        return (known or {}).get((provider, token))

    service = CompanyDiscoveryService(
        search=search,
        budget=budget,
        known_board=known_board,
        scanner=boards or FakeBoards({}),
        pages=pages or FakePages(),
        record=record,
        index=index,
        live_jobs=live_jobs,
        cache=cache,
        on_found=on_found,
        # The wide-board searches have their own tests below.
        policy=policy or NO_WIDE,
    )
    return service, search


_HITS = [
    SearchHit("https://boards.greenhouse.io/acme/jobs/1", "Backend Engineer at Acme"),
    SearchHit("https://boards.greenhouse.io/acme/jobs/2", "Senior Backend Engineer at Acme"),
    SearchHit("https://jobs.ashbyhq.com/zeta", "Zeta Labs"),
    SearchHit("https://jobs.lever.co/coda", "Coda - Backend Engineer"),
    SearchHit("https://jobs.lever.co/skyways", "Skyways - Backend Engineer"),
    SearchHit("https://www.indeed.com/jobs", "Backend Engineer Jobs"),
]
_BOARDS = {
    "acme": [_job("1", "Backend Engineer"), _job("2", "Senior Backend Engineer")],
    "zeta": [_job("z1", "Backend Engineer", locations=("Lahore, Pakistan",))],
    "coda": [_job("c1", "Backend Engineer", links=("https://coda.co/about",))],
    "skyways": [_job("s1", "Backend Engineer", locations=("Austin, TX",))],
}


async def test_each_candidate_is_proven_by_the_cheapest_evidence():
    pages = FakePages(
        board_sites={"zeta": "zetalabs.io"},
        sites={
            "skywaysonline.pk": [("https://skywaysonline.pk/careers", "<p>No board</p>", True)],
            "skyways.com": [("https://skyways.com/", _links("jobs.lever.co/skyways"), False)],
        },
    )
    service, search = _service(
        {
            '"Backend Engineer"': _HITS,
            '"Skyways"': [
                SearchHit("https://skywaysonline.pk/"),
                SearchHit("https://skyways.com/"),
            ],
        },
        known={("greenhouse", "acme"): "acme.com"},
        boards=FakeBoards(_BOARDS),
        pages=pages,
    )
    result = await service.run(DiscoveryRequest(roles=ROLES))

    by_domain = {c.domain: c for c in result.candidates}
    assert {d: c.resolution for d, c in by_domain.items()} == {
        "acme.com": Resolution.KNOWN_BOARD,
        "zetalabs.io": Resolution.BOARD_SITE_LINK,
        "coda.co": Resolution.POSTING_LINK,
        "skyways.com": Resolution.SITE_LINK,
    }
    assert by_domain["acme.com"].posting.external_id == "1"
    # The board's other posting for the role travels along.
    assert [job.title for job in by_domain["acme.com"].alternatives] == ["Senior Backend Engineer"]
    # A board home page: the matching posting was chosen from the board.
    assert by_domain["zetalabs.io"].posting.locations == ("Lahore, Pakistan",)
    assert all(c.confidence == "high" for c in result.candidates)
    # The site named after Skyways' board proved it: no paid name search.
    assert result.usage.calls == 1 and result.usage.resolution_searches == 0
    # The free guess (skyways.com) is tried first; it links the board.
    assert pages.site_reads == ["skyways.com"]
    assert result.rejected == {"unidentified_employer": 1}

    stages = [t["stage"] for t in result.timings]
    for stage in ("search", "queries", "proof"):
        assert stage in stages
    assert all(t["ms"] >= 0 and t["at_ms"] >= 0 for t in result.timings)


async def test_unproven_closed_unreadable_and_unmatched_candidates_are_rejected():
    hits = [
        SearchHit("https://boards.greenhouse.io/gone/jobs/9", "Backend Engineer at Gone"),
        SearchHit("https://boards.greenhouse.io/broken/jobs/1", "Backend Engineer at Broken"),
        SearchHit("https://jobs.ashbyhq.com/salesonly", "Salesonly"),
        SearchHit("https://jobs.ashbyhq.com/nameless", "Nameless"),
    ]
    boards = FakeBoards(
        {
            "gone": [_job("1", "Account Executive")],
            "broken": "fail",
            "salesonly": [_job("1", "Account Executive")],
            "nameless": [_job("1", "Backend Engineer")],
        }
    )
    service, _ = _service(
        {'"Backend Engineer"': hits},
        known={("greenhouse", "gone"): "gone.com", ("ashby", "salesonly"): "salesonly.com"},
        boards=boards,
    )
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert result.candidates == []
    assert result.rejected == {
        "closed": 1,
        "board_unreadable": 1,
        "no_matching_posting": 1,
        "unproven": 1,
    }


async def test_a_gone_posting_falls_back_to_the_boards_closest_matching_role():
    hit = SearchHit("https://boards.greenhouse.io/acme/jobs/9", "Backend Engineer at Acme")
    boards = FakeBoards(
        {
            "acme": [
                _job("1", "Data Engineer"),
                _job("2", "Backend Engineer, Payments"),
                _job("3", "Account Executive"),
            ]
        },
        incomplete=True,
    )
    service, _ = _service(
        {'"Backend Engineer"': [hit]}, known={("greenhouse", "acme"): "acme.com"}, boards=boards
    )

    result = await service.run(DiscoveryRequest(roles=ROLES))

    [candidate] = result.candidates
    assert candidate.domain == "acme.com"
    assert candidate.posting.external_id == "2"
    assert "board_unreadable" not in result.rejected


async def test_a_gone_posting_on_an_incomplete_board_with_nothing_else_is_not_confirmed():
    hit = SearchHit("https://boards.greenhouse.io/acme/jobs/9", "Backend Engineer at Acme")
    boards = FakeBoards({"acme": [_job("3", "Account Executive")]}, incomplete=True)
    service, _ = _service(
        {'"Backend Engineer"': [hit]}, known={("greenhouse", "acme"): "acme.com"}, boards=boards
    )

    result = await service.run(DiscoveryRequest(roles=ROLES))

    assert result.candidates == []
    assert result.rejected == {"board_unreadable": 1}


async def test_a_company_found_by_name_is_proven_through_the_board_its_site_links():
    hit = SearchHit(
        "https://www.linkedin.com/jobs/view/1", "Acme hiring Backend Engineer in Berlin | LinkedIn"
    )
    pages = FakePages(
        sites={
            "acme.com": [
                ("https://acme.com/", "<p>Home</p>", False),
                ("https://acme.com/careers", _links("job-boards.greenhouse.io/acme"), True),
            ]
        }
    )
    service, _ = _service(
        {'"Backend Engineer"': [hit], '"Acme"': [SearchHit("https://acme.com/")]},
        boards=FakeBoards({"acme": [_job("1", "Backend Engineer")]}),
        pages=pages,
    )
    result = await service.run(DiscoveryRequest(roles=ROLES))
    [acme] = result.candidates
    assert (acme.domain, acme.resolution) == ("acme.com", Resolution.CAREERS_PAGE_LINK)
    assert acme.proof_url == "https://acme.com/careers"
    assert acme.posting.title == "Backend Engineer"


async def test_a_jobs_page_listing_other_companies_does_not_prove_ownership():
    hit = SearchHit(
        "https://www.linkedin.com/jobs/view/1", "Acme hiring Backend Engineer in Berlin | LinkedIn"
    )
    listed = ["job-boards.greenhouse.io/acme"] + [f"jobs.ashbyhq.com/customer{n}" for n in range(5)]
    pages = FakePages(
        sites={"acme.com": [("https://acme.com/jobs", _links(*listed), True)]},
    )
    service, _ = _service(
        {'"Backend Engineer"': [hit], '"Acme"': [SearchHit("https://acme.com/")]},
        boards=FakeBoards({"acme": [_job("1", "Backend Engineer")]}),
        pages=pages,
    )

    result = await service.run(DiscoveryRequest(roles=ROLES))

    assert result.candidates == []
    assert result.rejected == {"unproven": 1}


async def test_unreadable_search_links_are_proven_by_their_title_name():
    hit = SearchHit("https://www.google.com/goto?url=CAESeg", "Betr - Backend Engineer - Mobile")
    pages = FakePages(
        sites={"betr.com": [("https://betr.com/", _links("jobs.lever.co/betr"), False)]}
    )
    service, _ = _service(
        {'"Backend Engineer"': [hit], '"Betr"': [SearchHit("https://betr.com/")]},
        boards=FakeBoards({"betr": [_job("1", "Backend Engineer")]}),
        pages=pages,
    )
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert [(c.domain, c.source) for c in result.candidates] == [
        ("betr.com", CandidateSource.SEARCH_TITLE)
    ]


async def test_index_postings_come_first_and_proven_boards_are_recorded():
    indexed = Candidate(
        source=CandidateSource.INDEX,
        company_name=None,
        domain="indexed.com",
        resolution=Resolution.KNOWN_BOARD,
        ats_provider="ashby",
        ats_token="indexed",
        posting_id="1",
        posting=_job("1", "Backend Engineer"),
        evidence=[HitEvidence(url="https://x/1", title=None, snippet=None, query_index=-1)],
    )

    async def index(request):
        return [indexed]

    recorded = []

    async def record(domain, board, scan):
        recorded.append((domain, board.ref.token, board.source.value))

    boards = FakeBoards(_BOARDS)
    service, _ = _service(
        {'"Backend Engineer"': _HITS[:1]},
        known={("greenhouse", "acme"): "acme.com"},
        boards=boards,
        index=index,
        record=record,
    )
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert [c.domain for c in result.candidates] == ["indexed.com", "acme.com"]
    assert boards.scanned == ["acme"]  # the indexed posting needs no scan
    # Already associated: recorded with the weakest source, which never
    # replaces the stored one.
    assert recorded == [("acme.com", "acme", "posting_link")]


async def test_excluded_domains_and_the_candidate_cap():
    service, _ = _service(
        {'"Backend Engineer"': _HITS},
        known={("greenhouse", "acme"): "acme.com"},
        boards=FakeBoards(_BOARDS),
        pages=FakePages(board_sites={"zeta": "zetalabs.io"}),
    )
    result = await service.run(
        DiscoveryRequest(roles=ROLES, exclude_domains=("acme.com",), max_candidates=1)
    )
    assert [c.domain for c in result.candidates] == ["zetalabs.io"]
    assert result.rejected["excluded"] == 1


async def test_budget_stops_searching_without_failing():
    service, search = _service({'"Backend Engineer"': _HITS}, calls=1, boards=FakeBoards(_BOARDS))
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert len(search.queries) == 1
    # Without a name search nothing can be proven but what the boards show.
    assert result.rejected["unproven"] >= 1
    assert "budget spent" in result.warnings[0]
    assert "budget_spent" in {t.get("outcome") for t in result.timings}


class _Runtime:
    def __init__(self, candidates=(), error=None):
        self.candidates, self.error, self.requests = list(candidates), error, []

    async def search(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return RuntimeSearchResult(
            candidates=[RuntimeCandidate(SearchTrack.REGISTER, c) for c in self.candidates]
        )


def _lead(domain="lead.io"):
    return Candidate(
        source=CandidateSource.COMPANY_SITE,
        company_name="Lead",
        domain=domain,
        origin="register",
    )


def _indexed(domain):
    return Candidate(
        source=CandidateSource.INDEX,
        company_name=None,
        domain=domain,
        resolution=Resolution.KNOWN_BOARD,
        ats_provider="ashby",
        ats_token=domain.split(".")[0],
        posting_id="1",
        posting=_job("1", "Backend Engineer", description="Python and Go. " * 300),
        origin="index",
        evidence=[HitEvidence(url="https://x/1", title=None, snippet=None, query_index=-1)],
    )


def _with_runtime(runtime, *, indexed=0, reachable=("lead.io",), boards=None):
    async def index(request):
        return [_indexed(f"i{n}.com") for n in range(indexed)]

    service, _ = _service(
        {}, boards=boards or FakeBoards(_BOARDS), pages=FakePages(reachable=reachable), index=index
    )
    service._runtime_search = runtime
    return service


async def test_runtime_search_always_runs_even_when_the_index_is_enough():
    runtime = _Runtime([_lead()])
    service = _with_runtime(runtime, indexed=12)
    await service.run(DiscoveryRequest(roles=ROLES, keywords=("go",)))
    assert runtime.requests[0].roles == ROLES
    assert runtime.requests[0].keywords == ("go",)


async def test_the_ats_search_and_the_runtime_search_run_in_parallel():
    started = {"ats": asyncio.Event(), "runtime": asyncio.Event()}

    class Waiting(_Runtime):
        async def search(self, request):
            started["runtime"].set()
            await asyncio.wait_for(started["ats"].wait(), 2)  # never set if run one after the other
            return await super().search(request)

    class AtsSearch(FakeSearch):
        async def search(self, query):
            started["ats"].set()
            await asyncio.wait_for(started["runtime"].wait(), 2)
            return await super().search(query)

    service = _with_runtime(Waiting([_lead()]))
    service._search = AtsSearch(OlostepCallBudget(8), {})
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert "lead.io" in [c.domain for c in result.candidates]


async def test_a_register_lead_with_a_reachable_site_is_labeled_domain_check():
    service = _with_runtime(_Runtime([_lead()]))
    result = await service.run(DiscoveryRequest(roles=ROLES))
    [lead] = result.candidates
    assert (lead.domain, lead.verified_via, lead.origin) == ("lead.io", "domain_check", "register")
    assert lead.posting is None and lead.confidence == "medium"
    assert lead.resolution is Resolution.DOMAIN_CHECK


async def test_a_register_lead_whose_site_does_not_answer_is_rejected():
    service = _with_runtime(_Runtime([_lead("dead.io")]), reachable=())
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert result.candidates == []
    assert result.rejected == {"domain_unreachable": 1}


async def test_pre_verified_index_candidates_skip_proof():
    boards = FakeBoards(_BOARDS)
    service = _with_runtime(_Runtime(), indexed=3, boards=boards)
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert boards.scanned == []
    assert {(c.verified_via, c.origin) for c in result.candidates} == {("ats_proof", "index")}
    assert len(result.candidates) == 3


async def test_open_web_runs_only_when_fewer_than_five_candidates_were_found():
    class Reader:
        def __init__(self):
            self.calls = 0

        async def companies_from_hits(self, hits, *, roles, query_index):
            self.calls += 1
            return []

    request = DiscoveryRequest(roles=ROLES, locations=("Berlin", "Germany"), onsite=True)
    few = _with_runtime(_Runtime(), indexed=4)
    few._open_web = Reader()
    await few.run(request)
    assert few._open_web.calls > 0

    enough = _with_runtime(_Runtime([_lead()]), indexed=4)
    enough._open_web = Reader()
    await enough.run(request)
    assert enough._open_web.calls == 0


async def test_open_web_starts_after_the_other_searches():
    order = []

    class Reader:
        async def companies_from_hits(self, hits, *, roles, query_index):
            order.append("open_web")
            return []

    class Search(FakeSearch):
        async def search(self, query):
            order.append("ats" if "site:" in query else "open_web_search")
            return await super().search(query)

    runtime = _Runtime()
    service = _with_runtime(runtime)
    service._open_web = Reader()
    service._search = Search(OlostepCallBudget(8), {})
    await service.run(DiscoveryRequest(roles=ROLES, locations=("Berlin", "Germany"), onsite=True))
    assert order.index("open_web_search") > max(i for i, s in enumerate(order) if s == "ats")


async def test_runtime_search_failure_does_not_fail_the_run():
    service = _with_runtime(_Runtime(error=RuntimeError("boom")), indexed=1)
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert "runtime search failed" in result.warnings
    assert [c.domain for c in result.candidates] == ["i0.com"]


async def test_an_index_lookup_failure_does_not_fail_the_run():
    async def broken(request):
        raise RuntimeError("secret page text")

    service, _ = _service(
        {'"Backend Engineer"': _HITS[:1]}, index=broken, boards=FakeBoards(_BOARDS)
    )
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert "index search failed" in result.warnings


async def test_the_response_carries_the_posting_text_city_and_labels():
    service = _with_runtime(_Runtime(), indexed=1)
    result = await service.run(DiscoveryRequest(roles=ROLES))
    body = result_to_dict(result)["candidates"][0]
    assert (body["verified_via"], body["origin"]) == ("ats_proof", "index")
    posting = DiscoveredPosting.model_validate(body["posting"])
    assert len(posting.description) == 2000
    assert posting.city is None  # "Remote" names no city
    assert _city(("Berlin, Germany",)) == "Berlin"
    assert _city(("Austin, TX, US",)) == "Austin"
    assert _city(("Germany",)) is None
    assert _city(("Remote, Germany",)) is None
    assert _city(()) is None
    boardless = DiscoveredCompany.model_validate(
        {**body, "verified_via": "domain_check", "origin": "register", "posting": None}
    )
    assert boardless.posting is None


class _TimingOut(FakeSearch):
    """Olostep's gateway timing out on the searches in `failing` (all, if None)."""

    def __init__(self, budget, answers, failing=None):
        super().__init__(budget, answers)
        self.failing = failing

    async def search(self, query):
        self.budget.reserve()
        self.queries.append(query)
        if self.failing is None or self.queries.index(query) in self.failing:
            raise OlostepUnavailable("http_504")
        return _HITS


def _two_role_request():
    return DiscoveryRequest(roles=("Backend Engineer", "Platform Engineer"))


async def test_every_search_failing_is_a_provider_failure_not_an_empty_result():
    service, _ = _service({})
    service._search = _TimingOut(OlostepCallBudget(8), {})

    with pytest.raises(DiscoveryProviderUnavailable):
        await service.run(_two_role_request())
    # Each of the two searches was tried twice.
    assert service.usage.failures == 4


class _TimesOutOnce(FakeSearch):
    """Olostep timing out on a burst, then answering the same search."""

    def __init__(self, budget, answers):
        super().__init__(budget, answers)
        self.attempts: dict[str, int] = {}

    async def search(self, query):
        self.budget.reserve()
        self.queries.append(query)
        self.attempts[query] = self.attempts.get(query, 0) + 1
        if self.attempts[query] == 1:
            raise OlostepUnavailable("http_504")
        return _HITS


async def test_searches_that_timed_out_are_retried_once_and_their_results_used():
    service, _ = _service(
        {}, boards=FakeBoards(_BOARDS), known={("greenhouse", "acme"): "acme.com"}
    )
    search = _TimesOutOnce(OlostepCallBudget(8), {})
    service._search = search

    result = await service.run(_two_role_request())

    assert result.candidates, "the retry should have found the companies"
    assert not any("searches failed" in warning for warning in result.warnings)
    searches = list(dict.fromkeys(search.queries))[:2]
    assert [search.attempts[query] for query in searches] == [2, 2]


async def test_a_search_is_retried_only_once():
    service, _ = _service({})
    search = _TimingOut(OlostepCallBudget(8), {})
    service._search = search

    with pytest.raises(DiscoveryProviderUnavailable):
        await service.run(_two_role_request())

    assert len(search.queries) == 4  # two searches, each tried twice


async def test_some_searches_failing_still_completes_and_says_so():
    service, _ = _service(
        {}, boards=FakeBoards(_BOARDS), known={("greenhouse", "acme"): "acme.com"}
    )
    service._search = _TimingOut(OlostepCallBudget(8), {}, failing={0})

    result = await service.run(_two_role_request())

    assert "1 of 2 searches failed" in result.warnings
    assert service.usage.failures == 2


async def test_failed_searches_do_not_hide_candidates_the_index_already_had():
    indexed = Candidate(
        source=CandidateSource.INDEX,
        company_name=None,
        domain="indexed.com",
        resolution=Resolution.KNOWN_BOARD,
        ats_provider="ashby",
        ats_token="indexed",
        posting_id="1",
        posting=_job("1", "Backend Engineer"),
        evidence=[HitEvidence(url="https://x/1", title=None, snippet=None, query_index=-1)],
    )

    async def index(request):
        return [indexed]

    service, _ = _service({}, index=index)
    service._search = _TimingOut(OlostepCallBudget(8), {})

    result = await service.run(DiscoveryRequest(roles=ROLES))

    assert [c.domain for c in result.candidates] == ["indexed.com"]
    assert "1 of 1 searches failed" in result.warnings


async def test_cache_hits_spend_no_budget():
    cache = MemoryCache()
    known = {("greenhouse", "acme"): "acme.com"}
    first, _ = _service(
        {'"Backend Engineer"': _HITS}, cache=cache, known=known, boards=FakeBoards(_BOARDS)
    )
    await first.run(DiscoveryRequest(roles=ROLES))
    second, search = _service({}, cache=cache, known=known, boards=FakeBoards(_BOARDS))
    result = await second.run(DiscoveryRequest(roles=ROLES))
    assert search.queries == []
    assert result.usage.calls == 0 and result.usage.cache_hits >= 1
    assert {t["outcome"] for t in result.timings if t["stage"] == "search"} == {"cache_hit"}
    assert "acme.com" in {c.domain for c in result.candidates}


async def test_policy_bounds_query_searches_and_proofs():
    service, search = _service({}, policy=replace(NO_WIDE, max_query_searches=2))
    await service.run(DiscoveryRequest(roles=("A role", "B role", "C role", "D role")))
    assert len(search.queries) == 2

    hits = [SearchHit(f"https://jobs.ashbyhq.com/co{i}", f"Co{i}") for i in range(5)]
    boards = FakeBoards({f"co{i}": [_job("1", "Backend Engineer")] for i in range(5)})
    service, _ = _service(
        {'"Backend Engineer"': hits},
        boards=boards,
        policy=DiscoveryPolicy(max_candidates_to_prove=3),
    )
    await service.run(DiscoveryRequest(roles=ROLES))
    assert len(boards.scanned) == 3


async def test_a_deep_request_proves_and_returns_more():
    hits = [SearchHit(f"https://jobs.ashbyhq.com/co{i}", f"Co{i}") for i in range(8)]
    policy = DiscoveryPolicy(max_candidates_to_prove=3, max_candidates_to_prove_deep=6)
    for asked, scanned in ((2, 3), (15, 3), (60, 6)):
        boards = FakeBoards({f"co{i}": [_job("1", "Backend Engineer")] for i in range(8)})
        service, _ = _service({'"Backend Engineer"': hits}, boards=boards, policy=policy)
        await service.run(DiscoveryRequest(roles=ROLES, max_candidates=asked))
        assert len(boards.scanned) == scanned


async def test_name_searches_are_capped_per_run():
    hits = [
        SearchHit(f"https://jobs.lever.co/co{i}", f"Co{i}corp - Backend Engineer") for i in range(5)
    ]
    boards = FakeBoards({f"co{i}": [_job("1", "Backend Engineer")] for i in range(5)})
    service, search = _service(
        {'"Backend Engineer"': hits},
        calls=20,
        boards=boards,
        policy=DiscoveryPolicy(max_name_searches=2, max_wide_searches=0),
    )
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert result.usage.resolution_searches == 2
    assert result.rejected["unproven"] == 5


async def test_a_name_searched_before_takes_nothing_from_the_allowance():
    from app.domain.company_discovery import Candidate

    def candidate(name):
        return Candidate(source=CandidateSource.SEARCH_TITLE, company_name=name)

    cache, one = MemoryCache(), DiscoveryPolicy(max_name_searches=1)
    answers = {'"Acme"': [SearchHit("https://acme.com/")]}
    first, _ = _service(answers, cache=cache, policy=one)
    assert await first._name_domains(candidate("Acme")) == ["acme.com"]

    second, search = _service({}, cache=cache, policy=one)
    await second._name_domains(candidate("Zeta"))  # the one search allowed
    assert await second._name_domains(candidate("Acme")) == ["acme.com"]
    assert len(search.queries) == 1


async def test_open_web_candidates_have_their_own_name_search_allowance():
    service, _ = _service({}, calls=20, policy=DiscoveryPolicy(max_name_searches=0))
    from app.domain.company_discovery import Candidate

    board_found = Candidate(source=CandidateSource.SEARCH_TITLE, company_name="Acme")
    web_found = Candidate(source=CandidateSource.OPEN_WEB, company_name="Arbisoft")
    assert await service._name_domains(board_found) == []
    await service._name_domains(web_found)
    assert service.usage.resolution_searches == 1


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


async def test_job_completes_and_grows_the_job_index(sessions, monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "company_discovery_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", SecretStr("fake"))
    now = datetime.now(UTC)
    board = JobBoard(
        id=uuid.uuid4(),
        provider="greenhouse",
        region="global",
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
        job, "_client", lambda budget, *_: _Closing(FakeSearch(budget, {'"Backend': _HITS[:1]}))
    )
    monkeypatch.setattr(job, "_scanner", lambda: FakeBoards(_BOARDS))
    monkeypatch.setattr(job, "PageReader", lambda *_args: FakePages())
    run = await _pending(sessions)

    await job.discover_companies({}, str(run.id))

    await sessions.refresh(run)
    assert run.status == "completed"
    [candidate] = run.result["candidates"]
    assert (candidate["domain"], candidate["resolution"]) == ("acme.com", "known_board")
    assert candidate["posting"]["title"] == "Backend Engineer"
    assert candidate["posting"]["visa_sponsorship"] == "not_stated"
    assert run.result["usage"]["calls"] == 2  # the usual boards, then the wider ones
    assert {"index", "search", "queries", "proof"} <= {t["stage"] for t in run.result["timings"]}
    assert company_discovery_api.to_result(run).candidates[0].posting.title == "Backend Engineer"
    # The proven board's scan went into the job index.
    titles = (
        await sessions.scalars(select(JobPosting.title).where(JobPosting.board_id == board.id))
    ).all()
    assert sorted(titles) == ["Backend Engineer", "Senior Backend Engineer"]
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
    monkeypatch.setattr(job, "_client", lambda budget, *_: _Closing(Refusing(budget, {})))
    run = await _pending(sessions, "d-2")
    await job.discover_companies({}, str(run.id))
    await sessions.refresh(run)
    assert (run.status, run.error_code) == ("failed", "provider_unavailable")
    # The failed run still reports what it spent.
    assert run.result["usage"]["provider"] == "olostep"
    assert company_discovery_api.to_result(run).usage["max_calls"] > 0


async def test_job_records_a_search_outage_as_provider_unavailable(sessions, monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(settings, "company_discovery_enabled", True)
    monkeypatch.setattr(settings, "olostep_api_key", SecretStr("fake"))
    monkeypatch.setattr(job, "_client", lambda budget, *_: _Closing(_TimingOut(budget, {})))
    run = await _pending(sessions, "d-3")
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


async def test_ten_people_can_use_all_their_searches_in_one_hour(pool, monkeypatch):  # noqa: F811
    # inroad-api gives a person 5 searches an hour; each can run twice here.
    shared = type(settings).model_fields["company_discovery_quota_runs_per_hour"].default
    monkeypatch.setattr(settings, "company_discovery_enabled", True)
    monkeypatch.setattr(settings, "company_discovery_quota_runs_per_hour", shared)
    monkeypatch.setattr(company_discovery_api, "get_redis_pool", lambda: pool)

    async def search(c, who, n: int):
        body = {"request_id": f"match:{n}", "roles": ["Backend Engineer"]}
        return await c.post("/v1/company-discovery", json=body, headers=as_(who))

    async with client() as c:
        accepted = [(await search(c, API, n)).status_code for n in range(10 * 5 * 2)]
        refused = await search(c, API, 100)
        other_service = await search(c, INTEL, 100)

    assert set(accepted) == {202}
    assert (refused.status_code, code(refused)) == (429, "quota_exceeded")
    assert 0 < refused.json()["error"]["details"]["retry_after_seconds"] <= 3600
    assert other_service.status_code == 202


# --- phase 1 (matching v2) ---------------------------------------------------------


async def test_each_query_takes_the_next_work_mode_and_skill():
    request = DiscoveryRequest(
        roles=("Software Engineer", "Backend Engineer", "Frontend Engineer", "Data Engineer"),
        keywords=("C++", "JavaScript", "TypeScript", "Python"),
        locations=("Lahore", "Pakistan"),
        remote=True,
        onsite=True,
        relocation=True,
    )
    queries = [q.split(" (site:")[0] for q in build_queries(request, limit=4)]
    assert queries == [
        '"Software Engineer" C++ remote (worldwide OR anywhere OR global OR Pakistan)',
        '"Backend Engineer" (Lahore OR Pakistan)',
        '"Frontend Engineer" TypeScript ("visa sponsorship" OR relocation)',
        '"Data Engineer" Python remote (worldwide OR anywhere OR global OR Pakistan)',
    ]


async def test_a_place_without_a_preference_is_onsite_and_every_ats_host_is_searched():
    request = DiscoveryRequest(
        roles=("Backend Engineer",), keywords=("Python", "Django"), locations=("Lahore",)
    )
    [query] = build_queries(request, limit=4)
    assert query.startswith('"Backend Engineer" Lahore (')
    assert "site:job-boards.greenhouse.io" in query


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
        scanner=FakeBoards({}),
        pages=FakePages(),
        policy=DiscoveryPolicy(
            max_query_searches=6, max_wide_searches=0, max_concurrent_searches=3
        ),
    )
    await service.run(DiscoveryRequest(roles=tuple(f"Role {i}" for i in range(6))))
    assert search.peak == 3
    assert len(search.queries) == 6


class SlowSitePages(FakePages):
    async def site_pages(self, domain):
        if domain == "slow.com":
            await asyncio.sleep(5)
        return await super().site_pages(domain)


async def test_a_slow_candidate_times_out_without_holding_the_others():
    hits = [
        SearchHit(
            "https://www.linkedin.com/jobs/view/1", "Slow hiring Backend Engineer | LinkedIn"
        ),
        SearchHit("https://boards.greenhouse.io/acme/jobs/1", "Backend Engineer at Acme"),
    ]
    service, _ = _service(
        {'"Backend Engineer"': hits, '"Slow"': [SearchHit("https://slow.com/")]},
        known={("greenhouse", "acme"): "acme.com"},
        boards=FakeBoards(_BOARDS),
        pages=SlowSitePages(),
        policy=DiscoveryPolicy(proof_timeout_seconds=0.2),
    )
    started = asyncio.get_running_loop().time()
    result = await service.run(DiscoveryRequest(roles=ROLES))
    assert asyncio.get_running_loop().time() - started < 2
    assert [c.domain for c in result.candidates] == ["acme.com"]
    assert result.rejected["proof_timeout"] == 1


async def test_a_relocation_query_names_the_chosen_regions():
    request = DiscoveryRequest(
        roles=("DevOps Engineer",),
        keywords=("Kubernetes",),
        relocation=True,
        relocation_places=("Canada", "UK"),
    )
    [query] = build_queries(request, limit=4)
    assert query.startswith(
        '"DevOps Engineer" Kubernetes ("visa sponsorship" OR relocation) (Canada OR UK) (site:'
    )


async def test_each_role_search_carries_its_own_skills_when_sent():
    request = DiscoveryRequest(
        roles=("Backend Engineer", "Frontend Engineer"),
        keywords=("C++", "JavaScript"),
        role_skills=(("Node.js", "GraphQL"), ("React", "Next.js")),
        remote=True,
    )
    queries = [q.split(" remote")[0] for q in build_queries(request, limit=4)]
    # Remote queries carry one skill: the role's best.
    assert queries == ['"Backend Engineer" Node.js', '"Frontend Engineer" React']


@pytest.mark.parametrize("skills", [["jane.doe@example.com"], ["a", "b", "c"]])
async def test_role_skills_are_held_to_the_same_criteria_rules(skills):
    from pydantic import ValidationError

    from app.schemas.company_discovery import CompanyDiscoveryRequest

    with pytest.raises(ValidationError):
        CompanyDiscoveryRequest(request_id="r", roles=["Engineer"], role_skills=[skills])
