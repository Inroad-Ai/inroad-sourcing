"""Himalayas' remote jobs: what is asked, how the answer is read, and that a
job is only shown when the employer's own board carries the same one, with
Himalayas' link. Bodies are cut from real answers of 2026-12-27; no network."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.ats.normalize import build_job
from app.discovery import live_jobs
from app.discovery.listed_jobs import as_listed, boards_named, same_job
from app.domain.company_discovery import (
    Candidate,
    CandidateSource,
    DiscoveryRequest,
    RejectReason,
    Resolution,
)
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    BoardRef,
    BoardScan,
    JobProvider,
    ScanOutcome,
    ScanReason,
    WorkplaceType,
)
from app.net.fetcher import SafeFetcher
from app.services import employer_boards
from app.services.candidate_proof import CandidateProof
from app.services.employer_boards import EmployerBoards
from app.services.live_job_search import LiveJobSearch
from tests.mock_transport import StreamingMockTransport, streaming_response
from tests.test_company_discovery import _service

TEXT = " ".join(f"word{n}" for n in range(80))
OTHER_TEXT = " ".join(f"other{n}" for n in range(80))
REQUEST = DiscoveryRequest(
    roles=("Backend Engineer",), locations=("Lahore", "Pakistan"), remote=True
)
ACME = BoardRef(JobProvider.GREENHOUSE, "acme")


def _raw(title="Backend Engineer", company="Acme Inc.", slug="acme-inc", **extra):
    path = f"/companies/{slug}/jobs/{title.lower().replace(' ', '-')}"
    return {
        "title": title,
        "companyName": company,
        "companySlug": slug,
        "guid": f"https://himalayas.app{path}",
        "applicationLink": f"https://himalayas.app{path}?utm_source=api",
        "locationRestrictions": ["Chad", "Pakistan"],
        "pubDate": int(time.time()) - 86400,
        "expiryDate": int(time.time()) + 86400,
        "description": f"<p>{TEXT}</p>",
        **extra,
    }


def _body(*jobs):
    return json.dumps({"jobs": list(jobs)}).encode()


def _own(title="Backend Engineer", text=TEXT, locations=("Remote",), job_id="1", links=()):
    return build_job(
        external_id=job_id,
        title=title,
        source_url=f"https://boards.greenhouse.io/acme/jobs/{job_id}",
        locations=list(locations),
        description=text,
        link_html=[f'<a href="{link}">x</a>' for link in links],
    )


def _listing(**extra):
    return live_jobs.parse_himalayas(_body(_raw(**extra)), home="PK")[0].job


def _params(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def test_only_remote_work_is_searched_by_the_persons_country():
    assert [_params(url) for url in live_jobs.himalayas_urls(REQUEST)] == [
        {"q": "Backend Engineer", "country": "PK", "page": "1"},
        {"q": "Backend Engineer", "country": "PK", "page": "2"},
    ]
    nowhere = DiscoveryRequest(roles=("Backend Engineer",), remote=True)
    assert _params(live_jobs.himalayas_urls(nowhere)[0])["worldwide"] == "true"
    assert live_jobs.himalayas_urls(replace(REQUEST, remote=False, onsite=True)) == []


def test_a_job_keeps_himalayas_link_unchanged_and_names_the_persons_country_first():
    found = live_jobs.parse_himalayas(_body(_raw()), home="PK")[0]
    assert (found.company, found.slug, found.domain) == ("Acme Inc.", "acme-inc", None)
    assert found.job.source_url.endswith("/backend-engineer?utm_source=api")
    assert found.job.locations == ("Pakistan", "Chad")
    assert found.job.workplace_type is WorkplaceType.REMOTE
    assert _listing(locationRestrictions=[]).locations == ("Worldwide",)


@pytest.mark.parametrize(
    "extra",
    [
        {"expiryDate": 1},
        {"applicationLink": "https://evil.example/x"},
        {"companySlug": None},
        {"companyName": " "},
        {"title": ""},
    ],
)
def test_expired_or_unusable_jobs_are_left_out(extra):
    assert live_jobs.parse_himalayas(_body(_raw(**extra))) == []


@pytest.mark.parametrize("body", [b"<html>", b"[]", b'{"jobs": 1}'])
def test_an_unexpected_body_is_an_error(body):
    with pytest.raises(live_jobs.LiveJobsParseError):
        live_jobs.parse_himalayas(body)


def test_boards_are_guessed_from_the_name_but_never_on_workable():
    refs = boards_named("Acme Inc.", "acme-inc")
    assert {ref.token for ref in refs} == {"acmeinc", "acme"}
    assert JobProvider.WORKABLE not in {ref.provider for ref in refs}


def test_the_same_job_has_the_same_title_and_text():
    assert same_job(_listing(), _own("Backend  engineer"))
    assert not same_job(_listing(), _own(text=OTHER_TEXT))  # a namesake's job
    assert not same_job(_listing(), _own("Frontend Engineer"))
    assert not same_job(_listing(), _own(text="Join us."))  # too short to tell
    assert not same_job(_listing(), _own(text=None))


def test_only_the_listed_job_takes_the_link_and_an_open_place():
    other = _own("Data Engineer", OTHER_TEXT, job_id="2")
    (job, untouched), listed = as_listed([_own(), other], [_listing()])
    assert listed and untouched is other
    assert job.source_url.startswith("https://himalayas.app/")
    assert job.locations == ("Pakistan", "Chad")

    # What the employer says about the place stands.
    (abroad,), _ = as_listed([_own(locations=("Berlin, Germany",))], [_listing()])
    assert (abroad.locations, abroad.country) == (("Berlin, Germany",), "DE")
    (wide,), _ = as_listed([_own(locations=("Remote - EMEA",))], [_listing()])
    assert wide.locations == ("Remote - EMEA",)
    assert as_listed([other], [_listing()]) == ([other], False)


class _Boards:
    """ref -> its jobs, or the reason it could not be read."""

    def __init__(self, boards=None, otherwise=ScanReason.BOARD_NOT_FOUND):
        self.boards = boards or {}
        self.otherwise = otherwise
        self.calls = 0

    async def scan_boards(self, refs, prefer=None, search=None):
        self.calls += 1
        return {ref: self._scan(ref) for ref in refs}

    def _scan(self, ref):
        now = datetime.now(UTC)
        if ref in self.boards:
            return BoardScan(ref, now, ScanOutcome.COMPLETE, jobs=self.boards[ref])
        return BoardScan(ref, now, ScanOutcome.FAILED, reason=self.otherwise)


class _Cache:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ttl_seconds):
        self.data[key] = value


class _BrokenCache:
    async def get(self, key):
        raise ConnectionError

    async def set(self, key, value, ttl_seconds):
        raise ConnectionError


async def test_an_employers_board_is_looked_for_once_a_day():
    for boards, expected in ((_Boards({ACME: [_own()]}), ACME), (_Boards(), None)):
        finder = EmployerBoards(boards, _Cache())
        for _ in range(2):
            assert await finder.find("Acme Inc.", "acme-inc", [_listing()]) == expected
        assert boards.calls == 1


async def test_a_board_with_other_jobs_is_read_again_only_for_another_job():
    boards = _Boards({ACME: [_own(text=OTHER_TEXT), _own("Data Engineer", job_id="2")]})
    finder = EmployerBoards(boards, _Cache())
    for _ in range(2):
        assert await finder.find("Acme Inc.", "acme-inc", [_listing()]) is None
    assert boards.calls == 1
    assert await finder.find("Acme Inc.", "acme-inc", [_listing(title="Data Engineer")]) == ACME


async def test_a_board_too_slow_to_read_is_not_waited_for_twice(monkeypatch):
    class Slow(_Boards):
        async def scan_boards(self, refs, prefer=None, search=None):
            self.calls += 1
            await asyncio.sleep(5)

    monkeypatch.setattr(employer_boards, "_FIND_SECONDS", 0.01)
    boards = Slow()
    finder = EmployerBoards(boards, _Cache())
    for _ in range(2):
        assert await finder.find("Acme Inc.", "acme-inc", [_listing()]) is None
    assert boards.calls == 1


async def test_a_board_that_may_answer_later_is_asked_again():
    boards = _Boards(otherwise=ScanReason.RATE_LIMITED)
    finder = EmployerBoards(boards, _Cache())
    for _ in range(2):
        assert await finder.find("Acme Inc.", "acme-inc", [_listing()]) is None
    assert boards.calls == 2


async def test_a_cache_that_is_down_only_costs_asking_again():
    finder = EmployerBoards(_Boards({ACME: [_own()]}), _BrokenCache())
    assert await finder.find("Acme Inc.", "acme-inc", [_listing()]) == ACME


async def _search(answer, *, boards, request=REQUEST, cache=None):
    asked = []

    def handler(http: httpx.Request) -> httpx.Response:
        asked.append(http.url)
        if http.url.host != "himalayas.app":
            return streaming_response(503)
        return streaming_response(200, content=answer, headers={"content-type": "application/json"})

    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=StreamingMockTransport(handler))
    try:
        search = LiveJobSearch(fetcher, DEFAULT_JOB_BOARD_POLICY, boards=boards, cache=cache)
        found = await search.search(request)
    finally:
        await fetcher.aclose()
    return found, [url for url in asked if url.host == "himalayas.app"]


async def test_employers_come_back_with_their_board_still_to_be_proven():
    answer = _body(_raw(), _raw("Sales Manager"), _raw(company="Zeta", slug="zeta"))
    cache = _Cache()
    finder = EmployerBoards(_Boards({ACME: [_own()]}))
    found, asked = await _search(answer, boards=finder, cache=cache)
    assert len(asked) == 2

    (acme,) = found
    assert (acme.ats_provider, acme.ats_token) == ("greenhouse", "acme")
    assert (acme.domain, acme.resolution, acme.posting) == (None, None, None)
    assert [job.title for job in acme.listings] == ["Backend Engineer"]

    again, asked = await _search(answer, boards=finder, cache=cache)
    assert [c.ats_token for c in again] == ["acme"]
    assert asked == []  # its answers are cached, as its terms ask


async def test_workable_answers_are_kept_but_a_refusal_is_not():
    status, asked = [429], []

    def handler(http: httpx.Request) -> httpx.Response:
        asked.append(http.url)
        return streaming_response(
            status[0], content=b'{"jobs": []}', headers={"content-type": "application/json"}
        )

    fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY, transport=StreamingMockTransport(handler))
    search = LiveJobSearch(fetcher, DEFAULT_JOB_BOARD_POLICY, cache=_Cache())
    await search.search(REQUEST)
    refused = len(asked)
    status[0] = 200
    await search.search(REQUEST)
    answered = len(asked)
    await search.search(REQUEST)
    await fetcher.aclose()
    assert refused < answered == len(asked)


async def test_one_employer_failing_leaves_the_others():
    class Failing(EmployerBoards):
        async def find(self, company, slug, listings):
            if slug == "zeta":
                raise RuntimeError
            return ACME

    answer = _body(_raw(company="Zeta", slug="zeta"), _raw())
    found, _ = await _search(answer, boards=Failing(_Boards()))
    assert [c.company_name for c in found] == ["Acme Inc."]


async def test_himalayas_is_not_asked_when_off_or_for_office_work():
    assert (await _search(_body(_raw()), boards=None)) == ([], [])
    office = replace(REQUEST, remote=False, onsite=True)
    assert (await _search(_body(_raw()), boards=EmployerBoards(_Boards()), request=office))[1] == []


class _Pages:
    async def board_page(self, url):
        return None

    async def site_pages(self, domain):
        return []


async def _prove(jobs):
    named = []

    async def known_board(provider, token):
        return None

    async def name_domains(candidate):
        named.append(candidate)
        return []

    proof = CandidateProof(
        scanner=_Boards({ACME: jobs}),
        pages=_Pages(),
        known_board=known_board,
        name_domains=name_domains,
    )
    candidate = Candidate(
        source=CandidateSource.ATS_BOARD,
        company_name="Acme Inc.",
        ats_provider="greenhouse",
        ats_token="acme",
        listings=[_listing()],
    )
    (outcome,) = await proof.prove([candidate], REQUEST.roles)
    assert named == []  # never a paid search
    return outcome


async def test_a_proven_employer_is_shown_with_himalayas_link():
    outcome = await _prove([_own(links=["https://acme.com/about"])])
    assert (outcome.domain, outcome.verified_via) == ("acme.com", "ats_proof")
    assert outcome.posting.source_url.startswith("https://himalayas.app/")


async def test_an_employer_whose_site_is_not_shown_is_left_out():
    assert await _prove([_own()]) is RejectReason.UNPROVEN


async def test_a_job_the_employer_no_longer_lists_is_closed():
    jobs = [_own(text=OTHER_TEXT, links=["https://acme.com/about"])]
    assert await _prove(jobs) is RejectReason.CLOSED


@pytest.mark.parametrize(
    ("own_place", "link"),
    [("Remote", "himalayas.app"), ("Remote - Worldwide", "boards.greenhouse.io")],
)
async def test_the_employers_own_copy_is_used_unless_it_leaves_the_place_open(own_place, link):
    # The first person's search puts the employer's board in the job index. Its
    # copy said "Remote", which fits no one: the next person lost the job.
    own = _own(locations=(own_place,), links=["https://acme.com/about"])
    indexed = Candidate(
        source=CandidateSource.INDEX,
        company_name="Acme",
        domain="acme.com",
        resolution=Resolution.KNOWN_BOARD,
        posting=own,
        origin="index",
    )
    listed = Candidate(
        source=CandidateSource.ATS_BOARD,
        company_name="Acme Inc.",
        ats_provider="greenhouse",
        ats_token="acme",
        listings=[_listing()],
    )

    async def index(request):
        return [indexed]

    async def live(request):
        return [listed]

    service, _ = _service({}, index=index, boards=_Boards({ACME: [own]}), live_jobs=live)
    result = await service.run(REQUEST)
    (only,) = result.candidates
    assert urlsplit(only.posting.source_url).hostname == link
