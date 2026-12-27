"""Finding jobs outside tech: the wider board search, how close a title is to
a role, choosing by place, and the free ways to show who owns a board."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.ats.normalize import build_job
from app.discovery.board_identity import board_page_url, declared_site, likely_sites, own_board_refs
from app.discovery.company_candidates import (
    OUT_OF_REACH,
    build_wide_queries,
    candidate_from_hit,
    choice_order,
    out_of_reach,
    place_fit,
    relevant_title,
    role_closeness,
)
from app.discovery.visa_statement import Statement, visa_sponsorship
from app.domain.company_discovery import Candidate, CandidateSource, DiscoveryRequest, RejectReason
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    BoardRef,
    BoardScan,
    JobProvider,
    ScanOutcome,
    ScanReason,
    ScanStats,
    WorkplaceType,
)
from app.domain.olostep import SearchHit
from app.net.fetcher import SafeFetcher
from app.services.candidate_proof import CandidateProof, PageReader
from app.services.company_discovery import _fuller_name
from app.utils.countries import country_code
from tests.ats_helpers import T0
from tests.mock_transport import StreamingMockTransport, streaming_response


def _job(title, *locations, job_id="1", workplace=None):
    return build_job(
        external_id=job_id,
        title=title,
        source_url=f"https://x.example/{job_id}",
        locations=list(locations),
        workplace=workplace,
    )


@pytest.mark.parametrize(
    ("title", "role", "relevant"),
    [
        ("General Manager, Philadelphia", "Finance Manager", False),
        ("Sales Engineer", "Mechanical Engineer", False),
        ("Registered Manager", "Registered Nurse", False),
        ("Senior Accountant", "Accountant", True),
        ("Staff Nurse ICU/HDU", "ICU Nurse", True),
        ("Front End Developer", "Frontend Engineer", True),
        ("Full-Stack Developer", "Full Stack Engineer", True),
        ("Software Engineer", "Backend Engineer", True),
        ("Software Engineer", "Mechanical Engineer", False),
        ("Teachers of Maths", "Teacher", True),
        ("Chef de Partie", "Sous Chef", True),
        ("Chef(fe) d’équipe, Software", "Sous Chef", False),
        ("Chef de l'ingénierie", "Sous Chef", False),
        ("Engineer II", "Engineer", True),
        ("Full Stack Developer", "Frontend Engineer", True),
        ("Backend Engineer", "Full Stack Engineer", True),
        ("Backend Engineer", "Frontend Engineer", False),
        # Real openings of 2026-12-27: one field under many names...
        ("AI Engineer / AI Automation Specialist", "Machine Learning Engineer", True),
        ("AI Research Engineer (Multi-Modal Agents)", "Machine Learning Engineer", True),
        ("AI Inference Engineer QVAC (100% remote Worldwide)", "Machine Learning Engineer", True),
        ("AI Product Engineer", "Machine Learning Engineer", False),
        ("Senior Computer Vision Engineer", "Machine Learning Engineer", True),
        ("Senior Applied Scientist - Demand Forecast", "Data Scientist", True),
        # ...and others that only share a word with it.
        ("Learning and Development Specialist", "Machine Learning Engineer", False),
        ("IP and Data Privacy Counsel", "Data Scientist", False),
        ("Data Operations Manager", "Data Scientist", False),
        ("AI-Augmented QA Engineer", "AI Engineer", False),
    ],
)
def test_a_title_matches_on_the_words_that_name_the_role(title, role, relevant):
    assert relevant_title(title, (role,)) is relevant


def test_the_closer_title_scores_higher():
    roles = ("Backend Engineer",)
    scores = [
        role_closeness(t, roles)
        for t in ("Backend Engineer, Payments", "Backend Lead", "Software Engineer", "Accountant")
    ]
    assert scores == sorted(scores, reverse=True) and scores[-1] == 0


def test_an_exact_machine_learning_title_beats_a_related_one():
    roles = ("Machine Learning Engineer",)
    scores = [
        role_closeness(t, roles)
        for t in ("Machine Learning Engineer", "Machine Learning Lead", "Data Scientist")
    ]
    assert scores == sorted(scores, reverse=True) and len(set(scores)) == 3


def test_an_old_job_is_chosen_only_when_there_is_no_newer_one():
    now = datetime(2026, 12, 27, tzinfo=UTC)

    def order(title, days, place):
        posted = None if days is None else now - timedelta(days=days)
        job = replace(_job(title, "Remote"), posted_at=posted)
        return choice_order(job, ("Backend Engineer",), place, now=now)

    exact_but_old = order("Backend Engineer", 91, 0.5)
    related, exact = order("Software Engineer", 90, 0.25), order("Backend Engineer", 60, 0.25)
    newer = order("Backend Engineer", 5, 0.25)
    assert exact_but_old < related < exact < newer
    assert order("Backend Engineer", None, 0.5) > newer  # no date is not old


REMOTE, ONSITE = WorkplaceType.REMOTE, WorkplaceType.ONSITE


@pytest.mark.parametrize(
    ("job", "wants", "lost"),
    [
        (_job("X", "Poland", workplace=REMOTE), {"remote": True}, True),
        (_job("X", "Pakistan", workplace=REMOTE), {"remote": True}, False),
        (_job("X", "Karachi", workplace=REMOTE), {"remote": True}, False),
        (_job("X", "Poland", "Pakistan", workplace=REMOTE), {"remote": True}, False),
        # The posting leaves it open: the fit check decides.
        (_job("X", "Remote", workplace=REMOTE), {"remote": True}, False),
        (_job("X", "Remote - EMEA, London", workplace=REMOTE), {"remote": True}, False),
        (_job("X (Remote, International)", "Spain", workplace=REMOTE), {"remote": True}, False),
        # The other way of working.
        (_job("X", "Karachi, Pakistan", workplace=ONSITE), {"remote": True}, True),
        (_job("X", "Karachi, Pakistan", workplace=REMOTE), {"onsite": True}, True),
        (_job("X", "Karachi, Pakistan"), {"onsite": True}, False),
        (_job("X", "Karachi, Pakistan", workplace=ONSITE), {"onsite": True}, False),
        (_job("X", "Austin, United States", workplace=ONSITE), {"onsite": True}, True),
        # Someone moving can take a job anywhere.
        (_job("X", "Poland", workplace=ONSITE), {"remote": True, "relocation": True}, False),
    ],
)
def test_a_job_is_out_of_reach_only_when_the_posting_says_so(job, wants, lost):
    request = DiscoveryRequest(roles=("X",), locations=("Karachi", "Pakistan"), **wants)
    assert out_of_reach(job, request) is lost
    assert (place_fit(job, request) == OUT_OF_REACH) is lost


def test_nothing_is_out_of_reach_when_the_home_country_is_not_known():
    job = _job("X", "Poland", workplace=REMOTE)
    assert not out_of_reach(job, DiscoveryRequest(roles=("X",), remote=True))


def test_place_fit_prefers_the_city_then_the_country():
    request = DiscoveryRequest(roles=("X",), locations=("London", "United Kingdom"), onsite=True)
    fits = [
        place_fit(_job("X", place), request)
        for place in ("London, UK", "Bristol, United Kingdom", "Austin, United States")
    ]
    assert fits == [0.5, 0.25, OUT_OF_REACH]
    moving = DiscoveryRequest(
        roles=("X",),
        locations=("Karachi", "Pakistan"),
        relocation=True,
        relocation_places=("UK",),
    )
    assert place_fit(_job("X", "Leeds, United Kingdom"), moving) == 0.25
    assert place_fit(_job("X", "Milwaukee, WI"), moving) == 0.0  # "uk" inside a word
    remote = DiscoveryRequest(roles=("X",), locations=("Karachi", "Pakistan"), remote=True)
    home, open_to_all, away = (
        _job("X", p, workplace=REMOTE) for p in ("Pakistan", "Remote", "United States")
    )
    assert place_fit(home, remote) > place_fit(open_to_all, remote) > 0 > place_fit(away, remote)


def test_plain_uk_is_a_country():
    assert country_code("UK") == "GB"
    assert country_code("ZZ") is None


NHS_LINE = (
    "Certificate of Sponsorship Applications from job seekers who require current Skilled worker "
    "sponsorship to work in the UK are welcome and will be considered."
)


@pytest.mark.parametrize(
    ("text", "statement"),
    [
        (NHS_LINE, Statement.OFFERED),
        # Real adverts of 2026-12-27: the welcome line, and their own refusal.
        (
            "We are currently unable to offer a certificate of sponsorship for this post. "
            + NHS_LINE,
            Statement.NOT_OFFERED,
        ),
        ("Unfortunately, we are unable to offer sponsorship.", Statement.NOT_OFFERED),
        ("Please note: Sponsorship is not available for this role", Statement.NOT_OFFERED),
        ("visa sponsorship for this role is unfortunately not available", Statement.NOT_OFFERED),
        ("Please note that MMP is unable to sponsor work visas.", Statement.NOT_OFFERED),
        (
            "This post is not suitable for newly qualified nurses or applicants requiring a "
            "Skilled Worker visa sponsorship.",
            Statement.NOT_OFFERED,
        ),
        ("It does not meet the criteria for sponsorship.", Statement.NOT_OFFERED),
        # Refusing some is not refusing all, and is no offer either.
        ("Regrettably, we cannot offer sponsorship for all roles. " + NHS_LINE, Statement.OFFERED),
        (
            "To comply with regulations on Skilled Worker sponsorship, the Trust is unable to "
            "provide sponsorship to applicants who do not meet the criteria.",
            Statement.NOT_STATED,
        ),
        ("If you do not require sponsorship you are welcome to apply.", Statement.NOT_STATED),
        ("We raise sponsorship for the arts.", Statement.NOT_STATED),
    ],
)
def test_what_real_adverts_say_about_sponsorship(text, statement):
    assert visa_sponsorship(text) is statement


def test_a_mover_is_shown_jobs_that_offer_a_visa_first():
    moving = DiscoveryRequest(
        roles=("Nurse",),
        locations=("Karachi", "Pakistan"),
        relocation=True,
        relocation_places=("UK",),
    )

    def nurse(text):
        return build_job(
            external_id="1",
            title="Nurse",
            source_url="https://x.example/1",
            locations=["Leeds, United Kingdom"],
            description=text,
        )

    fits = [place_fit(nurse(t), moving) for t in (NHS_LINE, None, "We cannot offer sponsorship.")]
    assert fits == [1.0, 0.25, 0.0]


def test_wide_queries_name_the_place_the_person_most_wants():
    onsite = DiscoveryRequest(
        roles=("Teacher", "Tutor", "Coach"), locations=("Dubai", "United Arab Emirates")
    )
    queries = build_wide_queries(onsite, limit=2)
    assert len(queries) == 2
    assert queries[0].startswith('"Teacher" (Dubai OR United Arab Emirates) (site:myworkdayjobs')
    moving = DiscoveryRequest(
        roles=("Nurse",),
        locations=("Karachi", "Pakistan"),
        relocation=True,
        relocation_places=("UK",),
    )
    assert build_wide_queries(moving, limit=2)[0].startswith('"Nurse" (UK) (site:')
    assert "remote" in build_wide_queries(DiscoveryRequest(roles=("X",), remote=True), limit=1)[0]


@pytest.mark.parametrize(
    ("url", "title", "expected"),
    [
        (
            "https://jobs.smartrecruiters.com/OliverBonacini/744000160724019-sous-chef",
            "Sous Chef",
            ("smartrecruiters", "OliverBonacini", "global", "744000160724019", "Oliver Bonacini"),
        ),
        (
            "https://bupa.wd3.myworkdayjobs.com/en-US/EXT_CAREER/job/Leeds/Sous-Chef_R120",
            "Sous Chef",
            ("workday", "bupa/EXT_CAREER", "wd3", "R120", "Bupa"),
        ),
        (
            "https://careers-ovgcan.icims.com/jobs/33652/sous-chef/job",
            "Sous Chef in Toronto",
            ("icims", "careers-ovgcan", "global", "33652", "Ovgcan"),
        ),
        (
            "https://isp.wd3.myworkdayjobs.com/Jobs1",
            "I.S.P. Schools - Search for Jobs",
            ("workday", "isp/Jobs1", "wd3", None, "I.S.P. Schools"),
        ),
    ],
)
def test_wide_board_hits_name_the_board_and_posting(url, title, expected):
    found = candidate_from_hit(SearchHit(url, title), query_index=0, roles=("Sous Chef",))
    assert (
        found.ats_provider,
        found.ats_token,
        found.ats_region,
        found.posting_id,
        found.company_name,
    ) == expected


def test_an_application_form_or_another_job_is_not_a_candidate():
    form = SearchHit("https://jobs.smartrecruiters.com/oneclick-ui/company/Acme", "Sous Chef")
    other = SearchHit("https://jobs.smartrecruiters.com/Acme/744000160724019-x", "Accountant")
    roles = ("Sous Chef",)
    assert candidate_from_hit(form, query_index=0, roles=roles) is (
        RejectReason.UNIDENTIFIED_EMPLOYER
    )
    assert candidate_from_hit(other, query_index=0, roles=roles) is RejectReason.IRRELEVANT


def test_sites_a_board_name_suggests():
    assert likely_sites(BoardRef(JobProvider.ASHBY, "newtonx")) == ["newtonx.com"]
    assert likely_sites(BoardRef(JobProvider.GREENHOUSE, "smartlyio"))[1] == "smartly.io"
    assert likely_sites(BoardRef(JobProvider.WORKDAY, "bupa/EXT", "wd3")) == ["bupa.com"]


def test_a_smartrecruiters_advert_names_its_companys_site():
    ref = BoardRef(JobProvider.SMARTRECRUITERS, "Acme")
    assert board_page_url(ref) is None
    assert board_page_url(ref, "74") == "https://jobs.smartrecruiters.com/Acme/74"
    page = '<a href="https://www.acme.com/" class="nav-link">Home</a>'
    assert declared_site(JobProvider.SMARTRECRUITERS, page) == "acme.com"


def test_a_name_run_together_takes_the_spelled_out_one():
    assert _fuller_name("Globalschools", "Global Schools Group") == "Global Schools Group"
    assert _fuller_name("Acme", "Zeta Labs") == "Acme"
    assert _fuller_name(None, "Zeta") == "Zeta"


# --- reading a company's careers page -------------------------------------


async def _site_pages(routes, domain="acme.com", policy=DEFAULT_JOB_BOARD_POLICY, wait=0.0):
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        answer = routes.get(url, (404, ""))
        if answer[0] == 302:
            return streaming_response(302, headers={"location": answer[1]})
        return streaming_response(
            answer[0], content=answer[1].encode(), headers={"content-type": "text/html"}
        )

    fetcher = SafeFetcher(policy, transport=StreamingMockTransport(handler))
    reader = PageReader(fetcher, policy)
    time.sleep(wait)
    try:
        return await reader.site_pages(domain), requested
    finally:
        await fetcher.aclose()


async def test_a_careers_subdomain_is_read_under_its_own_robots():
    routes = {
        "https://acme.com/": (
            200,
            '<a href="/news/career-tips">tips</a><a href="https://careers.acme.com/">Careers</a>',
        ),
        "https://careers.acme.com/": (200, '<a href="https://jobs.lever.co/acme">Jobs</a>'),
    }
    pages, requested = await _site_pages(routes)
    assert [url for url, _, _ in pages] == ["https://acme.com/", "https://careers.acme.com/"]
    assert "https://careers.acme.com/robots.txt" in requested
    blocked = {**routes, "https://careers.acme.com/robots.txt": (200, "User-agent: *\nDisallow: /")}
    pages, requested = await _site_pages(blocked)
    assert [url for url, _, _ in pages] == ["https://acme.com/"]
    assert "https://careers.acme.com/" not in requested


async def test_a_careers_address_forwarding_to_a_board_proves_it_without_opening_it():
    board = "https://acme.wd3.myworkdayjobs.com/Careers"
    pages, requested = await _site_pages(
        {
            "https://acme.com/": (200, '<a href="https://careers.acme.com/">Careers</a>'),
            "https://careers.acme.com/": (302, board),
        }
    )
    url, html, is_careers = pages[1]
    assert is_careers
    assert own_board_refs(html, url) == {BoardRef(JobProvider.WORKDAY, "acme/Careers", "wd3")}
    assert board not in requested


async def test_the_reading_clock_starts_at_the_first_page():
    # 2026-12-27: it started with the run, so slow searches used it up and
    # every company page then read as missing.
    from dataclasses import replace

    policy = replace(DEFAULT_JOB_BOARD_POLICY, overall_timeout_seconds=0.2)
    pages, _ = await _site_pages({"https://acme.com/": (200, "home")}, policy=policy, wait=0.3)
    assert [url for url, _, _ in pages] == ["https://acme.com/"]


# --- choosing and rejecting -----------------------------------------------


class _Scanner:
    def __init__(self, scan):
        self.scan = scan
        self.searches = []

    async def scan_boards(self, refs, *, prefer=None, search=None):
        self.searches.append(search)
        return {ref: self.scan(ref) for ref in refs}


class _NoPages:
    async def board_page(self, url):
        return None

    async def site_pages(self, domain):
        return []


async def _prove(scan, *, posting_id="gone", place=None):
    async def known(provider, token):
        return "acme.com"

    async def names(candidate):
        return []

    scanner = _Scanner(scan)
    proof = CandidateProof(scanner=scanner, pages=_NoPages(), known_board=known, name_domains=names)
    candidate = Candidate(
        source=CandidateSource.ATS_BOARD,
        company_name="Acme",
        ats_provider="workday",
        ats_token="acme/Jobs1",
        ats_region="wd3",
        posting_id=posting_id,
        role_titles=["Sous Chef"],
    )
    [outcome] = await proof.prove([candidate], ("Line Cook", "Sous Chef"), place=place)
    return outcome, scanner


def _scan_with(jobs, reason, outcome=ScanOutcome.INCOMPLETE, entries=0):
    return lambda ref: BoardScan(
        ref=ref,
        observed_at=T0,
        outcome=outcome,
        reason=reason,
        jobs=jobs,
        stats=ScanStats(entries_seen=entries),
    )


@pytest.mark.parametrize(
    ("scan", "expected"),
    [
        (lambda ref: BoardScan.failed(ref, T0, ScanReason.BOARD_NOT_FOUND), RejectReason.CLOSED),
        (lambda ref: BoardScan.failed(ref, T0, ScanReason.TIMEOUT), RejectReason.BOARD_UNREADABLE),
        (_scan_with([], ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR), RejectReason.CLOSED),
        (_scan_with([], ScanReason.PAGE_LIMIT_REACHED, entries=12), RejectReason.CLOSED),
        (
            _scan_with([], ScanReason.PAGE_LIMIT_REACHED, entries=200),
            RejectReason.BOARD_UNREADABLE,
        ),
    ],
)
async def test_gone_is_not_called_unreadable(scan, expected):
    outcome, _ = await _prove(scan)
    assert outcome is expected


async def test_the_board_is_searched_for_the_role_and_the_right_place_is_chosen():
    jobs = [
        _job("Sous Chef", "Vancouver, Canada", job_id="1"),
        _job("Sous Chef", "Toronto, Canada", job_id="2"),
    ]
    request = DiscoveryRequest(roles=("Sous Chef",), locations=("Toronto", "Canada"))
    outcome, scanner = await _prove(
        _scan_with(jobs, ScanReason.PAGE_LIMIT_REACHED),
        place=lambda job: place_fit(job, request),
    )
    assert outcome.posting.external_id == "2"
    assert scanner.searches == ["Sous Chef"]
