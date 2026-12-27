"""GitHub developers: users search by language and place, then profiles.
SafeFetcher over httpx.MockTransport, never the network."""

from __future__ import annotations

import functools
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from pydantic import SecretStr

from app.core.settings import settings
from app.net.fetcher import SafeFetcher
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.db import people_search as search_db
from app.pipelines.people_search.jobs import find_people as job
from app.pipelines.people_search.schemas.plan import SearchPlan
from app.pipelines.people_search.steps.gates.stage import GatesStage
from app.pipelines.people_search.steps.github import rules
from app.pipelines.people_search.steps.github.stage import (
    FAILED_NOTE,
    FETCH_POLICY,
    RATE_LIMITED_NOTE,
    GithubStage,
)
from tests.mock_transport import StreamingMockTransport, streaming_response
from tests.people_helpers import TEST_KEY_V1, b64
from tests.people_search.fakes import FakeModel, OlostepFake, brief

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 12, 16, tzinfo=UTC)
POLICY = PeopleSearchPolicy()
PLAN = SearchPlan(
    kinds=["developer"],
    roles=["Maintainer"],
    topics=["Rust", "open source"],
    places=["Berlin", "Germany"],
    queries=["rust maintainers"],
)


def user(login: str, **values) -> dict:
    return {
        "login": login,
        "name": f"{login.capitalize()} Tester",
        "company": "@ferrous",
        "blog": "ferrous.dev",
        "location": "Berlin",
        "bio": "Rust compiler contributor.",
        "email": None,
        "html_url": f"https://github.com/{login}",
        "followers": 120,
        "updated_at": "2026-11-01T10:00:00Z",
    } | values


USERS = {
    "anna": user("anna", email="anna@ferrous.dev"),
    "ben": user("ben", name=None),
    "cara": user("cara", followers=3),
    # Profile last edited three years ago, but still pushing: active.
    "dan": user("dan", updated_at="2023-12-01T00:00:00Z"),
    "eve": user("eve", email="eve@users.noreply.github.com", company=None),
    # No push for two years: inactive.
    "fay": user("fay"),
}


def repo(name: str, pushed_at: str, stars: int = 10, **values) -> dict:
    return {
        "name": name,
        "language": "Rust",
        "description": f"{name} does things.",
        "stargazers_count": stars,
        "pushed_at": pushed_at,
        "fork": False,
    } | values


REPOS = {
    "anna": [
        repo("tiny", "2026-12-10T00:00:00Z", 4),
        repo("ferris-db", "2026-11-20T00:00:00Z", 1200),
        repo("fork-of-x", "2026-12-12T00:00:00Z", 9000, fork=True),
    ],
    "dan": [repo("dan-lib", "2026-10-01T00:00:00Z")],
    "eve": [repo("eve-cli", "2026-09-01T00:00:00Z")],
    "fay": [repo("old-thing", "2024-12-01T00:00:00Z", 500)],
}


def _json(status: int, body: object, headers: dict[str, str] | None = None) -> httpx.Response:
    return streaming_response(
        status,
        content=json.dumps(body).encode(),
        headers={"content-type": "application/json", **(headers or {})},
    )


class GithubFake:
    def __init__(self, statuses: dict[str, list[int]] | None = None) -> None:
        # Path -> the statuses to answer, in order; then 200.
        self.statuses = statuses or {}
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        queued = self.statuses.get(path)
        if queued:
            status = queued.pop(0)
            if status != 200:
                return _json(
                    status,
                    {"message": "rate limited"},
                    {"x-ratelimit-remaining": "0", "retry-after": "60"},
                )
        if path == "/search/users":
            return _json(200, {"items": [{"login": x} for x in USERS]})
        if path.endswith("/repos"):
            return _json(200, REPOS.get(path.split("/")[2], []))
        login = path.rsplit("/", 1)[-1]
        if login in USERS:
            return _json(200, USERS[login])
        return _json(404, {})

    def fetcher(self) -> SafeFetcher:
        return SafeFetcher(FETCH_POLICY, transport=StreamingMockTransport(self.handler))

    def queries(self) -> list[str]:
        return [
            parse_qs(urlsplit(str(r.url)).query)["q"][0]
            for r in self.requests
            if r.url.path == "/search/users"
        ]


async def run(fake: GithubFake, plan: SearchPlan = PLAN) -> tuple[SearchState, GithubStage]:
    fetcher = fake.fetcher()
    stage = GithubStage(fetcher, POLICY, clock=lambda: NOW)
    state = SearchState(brief=brief(who="Rust maintainers"), plan=plan, place="Berlin")
    await stage.run(state)
    await fetcher.aclose()
    return state, stage


async def test_developers_are_searched_by_language_and_place():
    fake = GithubFake()

    state, stage = await run(fake)

    assert fake.queries() == ["language:rust type:user location:Berlin followers:>20"]
    assert [p.name for p in state.people] == ["Anna Tester", "Dan Tester", "Eve Tester"]
    anna = state.people[0]
    assert (anna.org, anna.place, anna.email) == ("ferrous", "Berlin", "anna@ferrous.dev")
    assert anna.links.github == "https://github.com/anna"
    assert anna.links.website == "https://ferrous.dev"
    assert anna.sources[0].kind == "github" and "Anna Tester" in anna.sources[0].quote
    assert anna.sources[0].seen_at == NOW
    assert state.people[2].email is None  # a noreply address is not an email
    assert state.removed == {"github_no_name": 1, "github_few_followers": 1, "github_inactive": 1}
    # Repositories are read only for people who passed the profile checks.
    assert stage.usage() == {"github_searches": 1, "github_profiles": 6, "github_repo_reads": 4}


async def test_activity_is_the_newest_push_not_the_profile_edit():
    state, _ = await run(GithubFake())

    names = [p.name for p in state.people]
    assert "Dan Tester" in names  # profile edited 3 years ago, pushed this year
    assert "Fay Tester" not in names  # last push 2 years ago
    assert state.removed["github_inactive"] == 1


async def test_the_quote_and_context_show_the_repositories_best_known_first():
    state, _ = await run(GithubFake())

    anna = state.people[0]
    assert anna.sources[0].quote == (
        "Anna Tester. Rust compiler contributor. "
        "Repositories: ferris-db (Rust, 1.2k stars), tiny (Rust, 4 stars)."
    )
    assert anna.context is not None
    assert anna.context.startswith("Bio: Rust compiler contributor.")
    assert "- ferris-db (Rust, 1.2k stars): ferris-db does things." in anna.context
    assert "fork-of-x" not in anna.context  # forks are not their work
    assert len(anna.sources[0].quote) <= POLICY.max_quote_chars
    assert len(anna.context) <= POLICY.max_context_chars


def test_an_organisation_account_is_not_a_person():
    body = json.dumps(user("oneplus", name="OnePlus Open Source Software", type="Organization"))

    person, reason = rules.to_person(
        body.encode(), repos=[], seen_at=NOW, max_quote_chars=300, now=NOW
    )

    assert person is None and reason == "github_not_a_person"


def test_no_public_repositories_means_inactive():
    body = json.dumps(USERS["anna"]).encode()

    person, reason = rules.to_person(body, repos=[], seen_at=NOW, max_quote_chars=300, now=NOW)

    assert person is None and reason == "github_inactive"


def test_the_repositories_url_sorts_by_push():
    assert rules.repos_url("anna") == (
        "https://api.github.com/users/anna/repos?sort=pushed&per_page=5"
    )
    assert rules.repos_url("../x") is None


async def test_nothing_is_asked_of_github_unless_developers_are_wanted():
    fake = GithubFake()

    state, _ = await run(fake, PLAN.model_copy(update={"kinds": ["founder"]}))

    assert fake.requests == [] and state.people == []


async def test_at_most_two_searches_and_ten_profiles():
    fake = GithubFake()
    many = {f"u{n}": user(f"u{n}") for n in range(15)}
    USERS.update(many)
    try:
        plan = PLAN.model_copy(update={"topics": ["Rust", "Go", "Zig"]})
        await run(fake, plan)
    finally:
        for login in many:
            USERS.pop(login)

    assert len(fake.queries()) == 2
    profiles = [r for r in fake.requests if r.url.path.startswith("/users/")]
    assert sum(1 for r in profiles if not r.url.path.endswith("/repos")) == 10
    # 2 searches + 10 profiles + up to 10 repository reads fit 24 requests.
    assert sum(1 for r in profiles if r.url.path.endswith("/repos")) <= 10
    assert FETCH_POLICY.max_total_requests >= 2 + 10 + 10


@pytest.mark.parametrize("status", [403, 429])
async def test_a_rate_limit_stops_github_and_keeps_the_rest(status):
    fake = GithubFake({"/users/ben": [status]})

    state, _ = await run(fake)

    assert [p.name for p in state.people] == ["Anna Tester"]
    assert state.notes == [RATE_LIMITED_NOTE]
    assert not any(r.url.path == "/users/cara" for r in fake.requests)


async def test_a_5xx_is_tried_once_more():
    fake = GithubFake({"/search/users": [502]})

    state, _ = await run(fake)

    assert len(fake.queries()) == 2 and len(state.people) == 3 and state.notes == []


async def test_two_5xx_stop_github_with_a_note():
    fake = GithubFake({"/search/users": [500, 503]})

    state, _ = await run(fake)

    assert state.people == [] and state.notes == [FAILED_NOTE]


async def test_github_people_pass_the_gates_without_a_title():
    state, _ = await run(GithubFake())
    state.roles = ["Maintainer"]

    await GatesStage(POLICY).run(state)

    assert [p.name for p in state.people] == ["Anna Tester", "Dan Tester", "Eve Tester"]


def test_search_words_fall_back_to_topics_without_a_language():
    plan = SearchPlan(topics=["machine learning", "nlp"], roles=["Researcher"])

    assert rules.search_terms(plan, "ML researchers", 2) == ['"machine learning"', "nlp"]


def test_an_odd_login_is_never_put_in_a_url():
    assert rules.user_url("../admin") is None
    assert rules.user_url("anna-b") == "https://api.github.com/users/anna-b"


# --- the job ------------------------------------------------------------------------


@pytest.fixture
def sessions(db_session, monkeypatch):
    @asynccontextmanager
    async def factory():
        yield db_session

    monkeypatch.setattr(job, "async_session_factory", factory)
    monkeypatch.setattr(settings, "people_search_enabled", True)
    # Names are checked against removal requests; without keys none would pass.
    keys = SecretStr(f"1:active:{b64(TEST_KEY_V1)}")
    monkeypatch.setattr(settings, "people_suppression_keys", keys)
    return db_session


async def test_the_job_sends_githubs_headers_and_adds_developers(sessions, monkeypatch):
    github = GithubFake()
    olostep = OlostepFake(search=lambda q: [])
    plan = PLAN.model_dump()
    monkeypatch.setattr(settings, "github_token", SecretStr("gh-test-token"))
    monkeypatch.setattr(
        job,
        "SafeFetcher",
        functools.partial(SafeFetcher, transport=StreamingMockTransport(github.handler)),
    )
    monkeypatch.setattr(job, "_olostep", lambda budget, redis: olostep.client(budget))
    monkeypatch.setattr(job, "_llm", lambda budget: FakeModel(budget, plan=plan))
    search, _ = await search_db.create_or_get_existing(
        sessions,
        caller_service="inroad-api",
        request_id="run-9:0",
        brief={"who": "Rust maintainers", "where": ["Berlin"]},
    )

    await job.find_people({}, str(search.id))

    await sessions.refresh(search)
    headers = github.requests[0].headers
    assert headers["authorization"] == "Bearer gh-test-token"
    assert headers["accept"] == "application/vnd.github+json"
    assert headers["x-github-api-version"] == "2022-11-28"
    assert headers["user-agent"] == "inroad-sourcing"
    assert [p["name"] for p in search.result["people"]] == [
        "Anna Tester",
        "Dan Tester",
        "Eve Tester",
    ]
    usage = search.result["usage"]
    assert usage["github_searches"] == 1 and usage["github_profiles"] == 6
    assert usage["github_repo_reads"] == 4
    # GitHub is free: only the Olostep searches cost credits.
    assert usage["olostep_credits"] == 15 * olostep.count("searches")
    assert "gh-test-token" not in json.dumps(search.result)
