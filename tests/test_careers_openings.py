"""Openings read off a careers page during research, only when the site
links no job board."""

from __future__ import annotations

from types import SimpleNamespace

from app.ats.normalize import build_job
from app.db.careers_openings import from_list, to_list
from app.domain.job_board import BoardDiscoverySource, BoardRef, DiscoveredBoard, JobProvider
from app.domain.website_discovery import PageType
from app.services.company_research import CompanyResearchService, careers_page


def _clean(url: str, page_type: PageType, text: str):
    """A crawl document with just what careers_page reads."""
    return SimpleNamespace(final_url=url, page_type=page_type, clean_text=text)


def test_a_jobs_page_is_preferred_and_the_longest_of_its_kind_wins():
    docs = [
        _clean("https://acme.com/careers", PageType.CAREERS, "careers " * 50),
        _clean("https://acme.com/jobs", PageType.JOBS, "jobs " * 5),
        _clean("https://acme.com/jobs/all", PageType.JOBS, "jobs " * 20),
    ]

    assert careers_page(docs).final_url == "https://acme.com/jobs/all"
    assert careers_page([_clean("https://acme.com/", PageType.HOME, "home")]) is None


class _Reader:
    def __init__(self):
        self.calls = 0

    async def postings_from_careers_page(self, text, *, page_url, roles):
        self.calls += 1
        assert roles is None
        job = build_job(
            external_id="1", title="Backend Engineer", source_url=page_url, locations=["Remote"]
        )
        return [job]


def _crawl(documents, boards=()):
    return SimpleNamespace(documents=documents, board_references=list(boards))


async def test_the_careers_page_is_read_only_without_a_board():
    service = CompanyResearchService.__new__(CompanyResearchService)
    service._careers = _Reader()
    docs = [_clean("https://acme.com/careers", PageType.CAREERS, "Open positions Backend Engineer")]
    board = DiscoveredBoard(
        ref=BoardRef(provider=JobProvider.ASHBY, token="acme"),
        source=BoardDiscoverySource.CAREERS_PAGE_LINK,
        discovered_from_url="https://acme.com/careers",
    )

    assert await service._careers_openings(_crawl(docs, boards=[board])) == []
    assert service._careers.calls == 0

    (job,) = await service._careers_openings(_crawl(docs))
    assert (job.title, job.source_url) == ("Backend Engineer", "https://acme.com/careers")


def test_openings_round_trip_through_storage():
    job = build_job(
        external_id="1",
        title="Backend Engineer",
        source_url="https://acme.com/careers",
        locations=["Europe / Remote"],
    )

    (opening,) = from_list(to_list([job]))
    assert (opening.title, opening.locations, opening.url) == (
        "Backend Engineer",
        ("Europe / Remote",),
        "https://acme.com/careers",
    )
    assert to_list([]) is None and from_list(None) == []
