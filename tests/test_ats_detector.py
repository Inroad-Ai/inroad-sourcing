"""Board detection from untrusted URLs: only exact provider hosts and
strictly validated tokens ever produce a BoardRef."""

from __future__ import annotations

import pytest

from app.ats.detector import detect_board, is_valid_token
from app.domain.job_board import EU_REGION, GLOBAL_REGION, BoardRef, JobProvider


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://boards.greenhouse.io/acme",
            BoardRef(JobProvider.GREENHOUSE, "acme", GLOBAL_REGION),
        ),
        (
            "https://job-boards.greenhouse.io/acme/jobs/123",
            BoardRef(JobProvider.GREENHOUSE, "acme", GLOBAL_REGION),
        ),
        (
            "https://boards.greenhouse.io/embed/job_board?for=Acme_Co",
            BoardRef(JobProvider.GREENHOUSE, "Acme_Co", GLOBAL_REGION),
        ),
        ("https://jobs.lever.co/acme/abc-123", BoardRef(JobProvider.LEVER, "acme", GLOBAL_REGION)),
        ("https://jobs.eu.lever.co/acme", BoardRef(JobProvider.LEVER, "acme", EU_REGION)),
        (
            "http://jobs.ashbyhq.com/Acme-Inc",
            BoardRef(JobProvider.ASHBY, "Acme-Inc", GLOBAL_REGION),
        ),
    ],
)
def test_detects_supported_boards_preserving_token_case(url, expected):
    assert detect_board(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://acme.com/careers",
        "https://evilboards.greenhouse.io/acme",  # look-alike host
        "https://boards.greenhouse.io.evil.com/acme",
        "https://jobs.lever.co.evil.com/acme",
        "https://api.lever.co/v0/postings/acme",  # API host is not a board host
        "https://user:pw@jobs.lever.co/acme",
        "https://jobs.lever.co:8443/acme",
        "ftp://jobs.lever.co/acme",
        "https://jobs.lever.co/",
        "https://jobs.lever.co/../etc",
        "https://boards.greenhouse.io/embed/job_board",  # no ?for=
        "https://boards.greenhouse.io/embed/job_board?for=",
        "https://boards.greenhouse.io/embed/job_board?for=a/b",
        "javascript:alert(1)",
        "not a url",
        "http://[::1",  # malformed host: no board, and no exception
        "https://[bad/jobs",
    ],
)
def test_rejects_non_boards_and_unsafe_urls(url):
    assert detect_board(url) is None


@pytest.mark.parametrize("token", ["acme", "Acme-1", "a.b_c", "x" * 100])
def test_valid_tokens(token):
    assert is_valid_token(token)


@pytest.mark.parametrize(
    "token",
    ["", ".", "..", ".hidden", "-x", "a b", "a/b", "a?b", "x" * 101, "embed", "JOBS", "api"],
)
def test_invalid_tokens(token):
    assert not is_valid_token(token)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://jobs.smartrecruiters.com/acme/744000157427223",
            BoardRef(JobProvider.SMARTRECRUITERS, "acme", GLOBAL_REGION),
        ),
        (
            "https://careers.smartrecruiters.com/Acme-Co",
            BoardRef(JobProvider.SMARTRECRUITERS, "Acme-Co", GLOBAL_REGION),
        ),
        (
            "https://apply.workable.com/acme/",
            BoardRef(JobProvider.WORKABLE, "acme", GLOBAL_REGION),
        ),
        (
            "https://acme.workable.com/",
            BoardRef(JobProvider.WORKABLE, "acme", GLOBAL_REGION),
        ),
        (
            "https://acme.recruitee.com/",
            BoardRef(JobProvider.RECRUITEE, "acme", GLOBAL_REGION),
        ),
        (
            "https://acme.recruitee.com/o/engineer-123",
            BoardRef(JobProvider.RECRUITEE, "acme", GLOBAL_REGION),
        ),
    ],
)
def test_detects_new_providers(url, expected):
    assert detect_board(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://recruitee.com/",  # the bare apex is not a company subdomain
        "https://www.recruitee.com/",  # reserved subdomain
        "https://apply.recruitee.com/",  # reserved subdomain
        "https://a.b.recruitee.com/",  # more than one label
        "https://acme.recruitee.com.evil.com/",  # look-alike suffix
        "https://www.workable.com/",  # reserved subdomain
        "https://apply.workable.com/j/XXXX",  # job-only link: "j" is reserved
        "https://acme.smartrecruiters.com/",  # SmartRecruiters is not subdomain-based
    ],
)
def test_rejects_new_provider_lookalikes(url):
    assert detect_board(url) is None
