"""Stand-ins shared by the Hacker News tests: a fake official API, a matcher
that answers from a script, and sessions that commit into the test's own
transaction. Every item is synthetic."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.budget import FeedBudget
from app.domain.signal_identity import (
    Mention,
    ProofKind,
    ProofStep,
    Resolution,
    ResolutionMethod,
    ResolutionStatus,
)
from app.services.identity_matcher import MatchResult
from app.signals.hn import HIRING_THREAD_AUTHOR, HnThread, hiring_thread_month, parse_item
from tests.mock_transport import streaming_response

JSON = {"content-type": "application/json; charset=utf-8"}
HIRING = 100
WANTS = 101
FREELANCER = 102
USER_PATH = f"/v0/user/{HIRING_THREAD_AUTHOR}.json"
JOB_STORIES_PATH = "/v0/jobstories.json"
_ITEM_PATH = re.compile(r"^/v0/item/(\d+)\.json$")


def story(item_id: int, title: str, **fields: Any) -> dict[str, Any]:
    return {"id": item_id, "type": "story", "by": HIRING_THREAD_AUTHOR, "title": title, **fields}


def comment(item_id: int, text: str = "Acme | Engineer | Remote", **fields: Any) -> dict[str, Any]:
    return {
        "id": item_id,
        "type": "comment",
        "parent": HIRING,
        "time": 1790000000,
        "text": text,
        **fields,
    }


def job(item_id: int, title: str, url: str | None = None, **fields: Any) -> dict[str, Any]:
    """A job story as the API returns it: posted on 2026-11-10."""
    payload = {"id": item_id, "type": "job", "by": "founder", "time": 1794312000, "title": title}
    if url is not None:
        payload["url"] = url
    return {**payload, **fields}


def threads() -> dict[int, Any]:
    return {
        WANTS: story(WANTS, "Ask HN: Who wants to be hired? (October 2026)"),
        HIRING: story(HIRING, "Ask HN: Who is hiring? (October 2026)", kids=[1, 2, 3]),
        FREELANCER: story(FREELANCER, "Ask HN: Freelancer? Seeking freelancer? (October 2026)"),
    }


class FakeHnApi(httpx.AsyncBaseTransport):
    """Answers like the official API: JSON for users and items, `null` for
    an unknown item. `overrides` replaces the answer for one path."""

    def __init__(
        self,
        items: dict[int, Any] | None = None,
        *,
        submitted: list[int] | None = None,
        job_stories: list[int] | None = None,
        overrides: dict[str, httpx.Response] | None = None,
    ) -> None:
        self.job_stories = job_stories or []
        self.items = items if items is not None else threads()
        self.submitted = submitted if submitted is not None else [WANTS, HIRING, FREELANCER]
        self.overrides = overrides or {}
        self.requests: list[httpx.URL] = []
        self.in_flight = 0
        self.max_in_flight = 0

    def requested_item_ids(self) -> list[int]:
        return [int(m[1]) for url in self.requests if (m := _ITEM_PATH.match(url.path))]

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0)  # let concurrent requests overlap
            return self._answer(request.url.path)
        finally:
            self.in_flight -= 1

    def _answer(self, path: str) -> httpx.Response:
        if path in self.overrides:
            override = self.overrides[path]
            return streaming_response(
                override.status_code, content=override.content, headers=override.headers
            )
        if path == JOB_STORIES_PATH:
            return json_answer(self.job_stories)
        if path == USER_PATH:
            return json_answer({"id": HIRING_THREAD_AUTHOR, "submitted": self.submitted})
        match = _ITEM_PATH.match(path)
        if match is None:
            return streaming_response(404, content=b"null", headers=JSON)
        return json_answer(self.items.get(int(match[1])))


def json_answer(payload: Any) -> httpx.Response:
    return streaming_response(200, content=json.dumps(payload).encode(), headers=JSON)


def answer(status: int, content: bytes = b"null", headers: dict[str, str] | None = None):
    return httpx.Response(status, content=content, headers=headers or JSON)


class StubMatcher:
    """Answers with the given decisions in turn and records what it was asked."""

    def __init__(self, *answers: ResolutionStatus | Resolution | Exception) -> None:
        self.answers = list(answers)
        self.asked: list[Mention] = []

    async def match(self, mention: Mention, budget: FeedBudget) -> MatchResult:
        self.asked.append(mention)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        resolution = answer if isinstance(answer, Resolution) else decision(answer)
        return MatchResult(resolution=resolution, reason=resolution.status.value)


def decision(status: ResolutionStatus, domain: str = "acme.com") -> Resolution:
    resolved = status is ResolutionStatus.RESOLVED
    return Resolution(
        status=status,
        method=ResolutionMethod.ITEM_LINK_SITE_NAME,
        decided_at=datetime.now(UTC),
        resolver_version="site-name-v1",
        domain=domain,
        proof=(ProofStep(ProofKind.SITE_NAME, "Acme"),) if resolved else (),
    )


def savepoint_sessions(db: AsyncSession) -> Callable[[], AsyncSession]:
    """Sessions on the test's connection whose commits are savepoints, so
    the test's rollback still removes everything."""
    connection = db.bind

    def sessions() -> AsyncSession:
        return AsyncSession(
            bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        )

    return sessions


def hn_thread(
    thread_id: int, title: str = "Ask HN: Who is hiring? (September 2026)", **fields: Any
) -> HnThread:
    """A parsed hiring thread, as the reader returns it."""
    item = parse_item(json.dumps(story(thread_id, title, **fields)).encode())
    assert item is not None
    month = hiring_thread_month(item)
    assert month is not None
    return HnThread(item=item, month=month)
