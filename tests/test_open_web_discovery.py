"""Open-web discovery for employers not on ATS boards: a model reads search
results for the companies hiring and careers pages for their openings, and
nothing it says is used without a quote found in what it was given. The
model is a fake; search and pages are fakes too."""

from __future__ import annotations

from app.discovery.company_candidates import build_open_web_queries
from app.domain.company_discovery import CandidateSource, DiscoveryRequest, Resolution
from app.domain.llm import LLMBudgetExceededError
from app.domain.olostep import SearchHit
from app.extraction.schemas import (
    CareersPageExtraction,
    CareersPostingCandidate,
    EvidenceQuote,
    HiringCompanyCandidate,
    OpenWebHiringExtraction,
)
from app.services.open_web_discovery import OpenWebReader
from tests.fake_llm_provider import FakeStructuredLLMProvider
from tests.test_company_discovery import FakeBoards, FakePages, _service

ROLES = ("Backend Engineer",)
HITS = [
    SearchHit(
        "https://www.rozee.pk/job/1",
        "Backend Engineer - Arbisoft - Lahore",
        "Arbisoft is hiring a Backend Engineer in Lahore.",
    ),
    SearchHit("https://www.rozee.pk/job/2", "Backend Engineer - Confidential", "A client hires."),
]


def _company(name, *, url="https://www.rozee.pk/job/1", quote=None, role="Backend Engineer"):
    return HiringCompanyCandidate(
        company_name=name,
        role_title=role,
        location="Lahore",
        source_url=url,
        evidence=[EvidenceQuote(quote=quote or f"{name} is hiring")],
    )


def test_open_web_queries_are_for_onsite_requests_only():
    onsite = DiscoveryRequest(roles=ROLES, locations=("Lahore", "Pakistan"), onsite=True)
    assert build_open_web_queries(onsite, limit=2) == [
        '"Backend Engineer" jobs (Lahore OR Pakistan)'
    ]
    remote = DiscoveryRequest(roles=ROLES, locations=("Lahore", "Pakistan"), remote=True)
    assert build_open_web_queries(remote, limit=2) == []


async def test_only_quoted_employers_from_returned_results_are_kept():
    llm = FakeStructuredLLMProvider(
        responses={
            "OpenWebHiringExtraction": OpenWebHiringExtraction(
                companies=[
                    _company("Arbisoft"),
                    _company("Invented Co", quote="Invented Co is hiring"),
                    _company("Arbisoft Clone", url="https://elsewhere.example/1"),
                    _company("Rozee"),
                    _company("Confidential", url="https://www.rozee.pk/job/2", quote="A client"),
                    _company("Arbisoft", role="Sales Manager"),
                ]
            )
        }
    )
    found = await OpenWebReader(llm).companies_from_hits(HITS, roles=ROLES, query_index=0)
    assert [(c.company_name, c.source) for c in found] == [("Arbisoft", CandidateSource.OPEN_WEB)]


async def test_a_spent_model_budget_yields_nothing_not_a_guess():
    llm = FakeStructuredLLMProvider(error=LLMBudgetExceededError("spent"))
    assert await OpenWebReader(llm).companies_from_hits(HITS, roles=ROLES, query_index=0) == []


async def test_an_employer_without_a_board_is_proven_by_its_careers_page():
    careers_html = "<h1>Careers</h1><p>Senior Backend Engineer - Lahore</p><p>Office Assistant</p>"
    llm = FakeStructuredLLMProvider(
        responses={
            "OpenWebHiringExtraction": OpenWebHiringExtraction(companies=[_company("Arbisoft")]),
            "CareersPageExtraction": CareersPageExtraction(
                postings=[
                    CareersPostingCandidate(
                        title="Senior Backend Engineer",
                        location="Lahore",
                        evidence=[EvidenceQuote(quote="Senior Backend Engineer - Lahore")],
                    ),
                    CareersPostingCandidate(
                        title="Backend Engineer",
                        location="Karachi",
                        evidence=[EvidenceQuote(quote="not on the page")],
                    ),
                ]
            ),
        }
    )
    pages = FakePages(
        sites={"arbisoft.com": [("https://arbisoft.com/careers", careers_html, True)]}
    )
    service, search = _service(
        {"jobs (Lahore OR Pakistan)": HITS, '"Arbisoft"': [SearchHit("https://arbisoft.com/")]},
        boards=FakeBoards({}),
        pages=pages,
    )
    service._open_web = OpenWebReader(llm)
    service._proof._careers = service._careers_openings
    result = await service.run(
        DiscoveryRequest(roles=ROLES, locations=("Lahore", "Pakistan"), onsite=True)
    )
    [arbisoft] = result.candidates
    assert (arbisoft.domain, arbisoft.resolution) == (
        "arbisoft.com",
        Resolution.CAREERS_PAGE_POSTING,
    )
    assert arbisoft.posting.title == "Senior Backend Engineer"
    assert (arbisoft.posting.locations, arbisoft.posting.country) == (("Lahore",), "PK")
    # The unquoted Karachi opening was dropped.
    assert arbisoft.alternatives == []
    assert any("jobs (Lahore OR Pakistan)" in q for q in search.queries)
