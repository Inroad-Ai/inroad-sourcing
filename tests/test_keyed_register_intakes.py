"""UK Companies House and GitHub intakes over a mock transport (no real
network), plus the keyed-header plumbing."""

from __future__ import annotations

import base64
import json
from datetime import date

import httpx
import pytest
from pydantic import SecretStr

from app.core.settings import settings
from app.discovery import github_orgs
from app.discovery import uk_companies_house as ch
from app.domain.budget import JobBoardBudget
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.jobs import github_org_intake as github_job
from app.jobs import uk_companies_house_intake as ch_job
from app.jobs import worker
from app.jobs.register_common import API_POLICY
from app.net.fetcher import SafeFetcher
from app.services import github_org_intake, uk_companies_house_intake
from tests.mock_transport import StreamingMockTransport, streaming_response

JSON = {"content-type": "application/json"}


def _json(payload) -> httpx.Response:
    return streaming_response(200, content=json.dumps(payload).encode(), headers=JSON)


async def _no_sleep(_: float) -> None:
    return None


class _Store:
    def __init__(self) -> None:
        self.batches: list[list[RegisterEntry]] = []

    async def __call__(self, entries: list[RegisterEntry]) -> int:
        self.batches.append(entries)
        return len(entries)


def _fetcher(handler, **kwargs) -> SafeFetcher:
    return SafeFetcher(API_POLICY, transport=StreamingMockTransport(handler), **kwargs)


@pytest.mark.asyncio
async def test_extra_headers_are_sent_and_override_defaults():
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return _json({})

    f = _fetcher(handler, extra_headers={"X-Key": "k", "User-Agent": "Me/1"})
    await f.fetch("https://example.com/", budget=JobBoardBudget(API_POLICY))
    await f.aclose()
    assert seen[0].headers["x-key"] == "k" and seen[0].headers["user-agent"] == "Me/1"


def test_basic_auth_header_is_key_and_empty_password():
    value = ch.basic_auth_header("abc")["Authorization"]
    assert base64.b64decode(value.removeprefix("Basic ")) == b"abc:"


def _ch_body(rows) -> dict:
    return {
        "items": [
            {
                "company_number": n,
                "company_name": name,
                "company_status": status,
                "sic_codes": ["62012"],
                "registered_office_address": {"address_line_1": "1 High St", "locality": "Leeds"},
            }
            for n, name, status in rows
        ]
    }


def test_ch_url_and_parse():
    url = ch.build_search_url("62012", 100, 200, date(2026, 1, 1))
    assert (
        "sic_codes=62012" in url
        and "start_index=200" in url
        and "incorporated_from=2026-01-01" in url
    )
    [c] = ch.parse_search_results(json.dumps(_ch_body([("1", "Acme Ltd", "active")])).encode())
    assert c.address_snippet == "1 High St, Leeds" and c.sic_codes == ("62012",)
    with pytest.raises(ch.ChParseError):
        ch.parse_search_results(b"<html>")


@pytest.mark.asyncio
async def test_ch_intake_sends_auth_keeps_active_and_pages():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.host == ch.CH_HOST
        start = int(request.url.params["start_index"])
        if start == 0:
            rows = [(f"{i}", f"Co {i}", "active") for i in range(100)]
        else:
            rows = [("x", "Gone Ltd", "dissolved"), ("y", "Live Ltd", "active")]
        return _json(_ch_body(rows))

    store = _Store()
    fetcher = _fetcher(handler, extra_headers=ch.basic_auth_header("secret-key"))
    outcome = await uk_companies_house_intake.run(
        fetcher=fetcher, policy=API_POLICY, store=store, today=date(2026, 11, 28), sleep=_no_sleep
    )
    await fetcher.aclose()
    assert all(r.headers["authorization"].startswith("Basic ") for r in seen)
    ids = {e.external_id for e in store.batches[0]}
    assert "y" in ids and "x" not in ids
    assert outcome.found == 101  # same 100 rows repeat per code and dedupe
    assert store.batches[0][0].source == RegisterSource.UK_COMPANIES_HOUSE
    assert store.batches[0][0].country == "GB"


@pytest.mark.asyncio
async def test_ch_intake_counts_a_rejected_key_as_failed():
    def handler(request):
        return streaming_response(401, content=b'{"error":"unauthorised"}', headers=JSON)

    store = _Store()
    fetcher = _fetcher(handler)
    outcome = await uk_companies_house_intake.run(
        fetcher=fetcher, policy=API_POLICY, store=store, sleep=_no_sleep
    )
    await fetcher.aclose()
    assert outcome.failed == len(ch.TECH_SIC_CODES) and store.batches == []


def _repo(login, kind="Organization", homepage="https://acme.dev", stars=100):
    return {
        "name": "repo",
        "stargazers_count": stars,
        "language": "Python",
        "description": "d",
        "homepage": homepage,
        "owner": {"login": login, "type": kind},
    }


def test_github_parse_keeps_organisations_only_and_extracts_company_hosts():
    body = json.dumps({"items": [_repo("acme"), _repo("alice", "User")]}).encode()
    orgs = github_orgs.parse_repo_search(body)
    assert [o.org_login for o in orgs] == ["acme"]
    assert github_orgs.extract_homepage(orgs[0]) == "acme.dev"
    social = github_orgs.parse_repo_search(
        json.dumps({"items": [_repo("o", homepage="https://github.com/o/x")]}).encode()
    )
    assert github_orgs.extract_homepage(social[0]) is None
    with pytest.raises(github_orgs.GithubParseError):
        github_orgs.parse_repo_search(b"{}")


@pytest.mark.asyncio
async def test_github_intake_dedupes_orgs_and_skips_no_homepage():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _json(
            {
                "items": [
                    _repo("acme"),
                    _repo("acme"),
                    _repo("nosite", homepage=""),
                    _repo("p", "User"),
                ]
            }
        )

    store = _Store()
    fetcher = _fetcher(handler, extra_headers=github_orgs.auth_headers("tok"))
    outcome = await github_org_intake.run(
        fetcher=fetcher, policy=API_POLICY, store=store, sleep=_no_sleep
    )
    await fetcher.aclose()
    assert len(seen) == len(github_orgs.SEARCH_QUERIES) * github_org_intake.PAGES_PER_QUERY
    assert seen[0].headers["authorization"] == "Bearer tok"
    assert outcome.found == 1
    entry = store.batches[0][0]
    assert entry.external_id == "acme" and entry.raw_data["domain"] == "acme.dev"
    assert entry.source == RegisterSource.GITHUB_ORG


@pytest.mark.asyncio
async def test_github_intake_stops_a_query_on_rate_limit():
    def handler(request):
        return streaming_response(403, content=b'{"message":"rate limit"}', headers=JSON)

    fetcher = _fetcher(handler)
    outcome = await github_org_intake.run(
        fetcher=fetcher, policy=API_POLICY, store=_Store(), sleep=_no_sleep
    )
    await fetcher.aclose()
    assert outcome.requests == outcome.failed == len(github_orgs.SEARCH_QUERIES)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job", "fn", "flag", "key"),
    [
        (
            ch_job,
            "uk_companies_house_intake_job",
            "uk_companies_house_intake_enabled",
            "uk_companies_house_api_key",
        ),
        (github_job, "github_org_intake_job", "github_org_intake_enabled", "github_token"),
    ],
)
async def test_job_needs_flag_and_key_and_builds_no_fetcher_otherwise(
    monkeypatch, job, fn, flag, key
):
    built: list[object] = []
    monkeypatch.setattr(job, "SafeFetcher", lambda *a, **k: built.append(k))
    await getattr(job, fn)({})  # flag off
    monkeypatch.setattr(settings, flag, True)
    await getattr(job, fn)({})  # flag on, no key
    assert built == []
    monkeypatch.setattr(settings, key, SecretStr("k"))

    class _Stop(Exception):
        pass

    def boom(*a, **k):
        raise _Stop

    monkeypatch.setattr(job, "SafeFetcher", boom)
    with pytest.raises(_Stop):
        await getattr(job, fn)({})


def test_new_crons_are_registered():
    names = {c.name for c in worker.WorkerSettings.cron_jobs}
    assert {"cron:uk_companies_house_intake_job", "cron:github_org_intake_job"} <= names
