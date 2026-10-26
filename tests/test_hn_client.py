"""The Hacker News reader (app/services/hn_client.py) and its budget
(FeedBudget) and policy (HnIntakePolicy). A fake API stands in for
hacker-news.firebaseio.com: no real request is ever made, and every item is
synthetic."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from typing import Any

import httpx
import pytest

from app.domain.budget import BudgetScope, FeedBudget, SignalBudgetExceededError
from app.domain.signal_policy import DEFAULT_HN_POLICY, HnIntakePolicy
from app.domain.signals import SignalFailureCode
from app.services.hn_client import HnClient, HnFetchError, HnThread
from app.signals.hn import (
    HIRING_THREAD_AUTHOR,
    HN_API_HOST,
    MAX_ITEM_BYTES,
    hiring_thread_month,
    parse_item,
)
from tests.mock_transport import streaming_response

JSON = {"content-type": "application/json; charset=utf-8"}
HIRING = 100
WANTS = 101
FREELANCER = 102
USER_PATH = f"/v0/user/{HIRING_THREAD_AUTHOR}.json"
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
        overrides: dict[str, httpx.Response] | None = None,
    ) -> None:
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
        if path == USER_PATH:
            return _json({"id": HIRING_THREAD_AUTHOR, "submitted": self.submitted})
        match = _ITEM_PATH.match(path)
        if match is None:
            return streaming_response(404, content=b"null", headers=JSON)
        return _json(self.items.get(int(match[1])))


def _json(payload: Any) -> httpx.Response:
    return streaming_response(200, content=json.dumps(payload).encode(), headers=JSON)


def answer(status: int, content: bytes = b"null", headers: dict[str, str] | None = None):
    return httpx.Response(status, content=content, headers=headers or JSON)


def client(api: FakeHnApi, **policy: Any) -> HnClient:
    return HnClient(policy=replace(DEFAULT_HN_POLICY, **policy), transport=api)


def budget(max_requests: int = 100, deadline_seconds: float = 30.0) -> FeedBudget:
    return FeedBudget(max_requests=max_requests, deadline_seconds=deadline_seconds)


def hiring_thread() -> HnThread:
    item = parse_item(json.dumps(threads()[HIRING]).encode())
    assert item is not None
    month = hiring_thread_month(item)
    assert month is not None
    return HnThread(item=item, month=month)


# --- finding the thread ---------------------------------------------------------------


async def test_the_latest_hiring_thread_is_found_past_its_siblings():
    api = FakeHnApi()
    thread = await client(api).latest_hiring_thread(budget())
    assert thread is not None
    assert thread.item.id == HIRING
    assert thread.month.isoformat() == "2026-10-01"
    assert thread.item.kids == (1, 2, 3)
    # The user, then candidates newest first, stopping at the first match.
    assert [url.path for url in api.requests] == [
        USER_PATH,
        f"/v0/item/{WANTS}.json",
        f"/v0/item/{HIRING}.json",
    ]
    assert {url.host for url in api.requests} == {HN_API_HOST}


async def test_only_the_newest_candidates_are_looked_at():
    api = FakeHnApi(submitted=[WANTS, FREELANCER, HIRING])
    assert await client(api, max_thread_candidates=2).latest_hiring_thread(budget()) is None
    assert api.requested_item_ids() == [WANTS, FREELANCER]


async def test_no_hiring_thread_is_none_not_an_error():
    api = FakeHnApi(submitted=[])
    assert await client(api).latest_hiring_thread(budget()) is None


async def test_a_dead_or_unknown_thread_is_none():
    items = threads()
    items[HIRING]["dead"] = True
    assert await client(FakeHnApi(items)).thread(HIRING, budget()) is None
    assert await client(FakeHnApi()).thread(999, budget()) is None


@pytest.mark.parametrize(
    "body",
    [b"<html>oops</html>", b"[]", b'{"id": "someone_else", "submitted": [1]}', b"null"],
)
async def test_a_malformed_user_answer_is_malformed_content(body):
    api = FakeHnApi(overrides={USER_PATH: answer(200, body)})
    with pytest.raises(HnFetchError) as error:
        await client(api).latest_hiring_thread(budget())
    assert error.value.code is SignalFailureCode.MALFORMED_CONTENT


@pytest.mark.parametrize(
    ("status", "code", "attempts"),
    [
        (404, SignalFailureCode.NOT_FOUND, 1),
        (429, SignalFailureCode.RATE_LIMITED, 1),
        (403, SignalFailureCode.UNEXPECTED_STATUS, 1),
        # SafeFetcher retries 502-504 twice; every attempt is charged.
        (503, SignalFailureCode.PROVIDER_UNAVAILABLE, 3),
    ],
)
async def test_http_failures_map_to_signal_codes(status, code, attempts):
    api = FakeHnApi(overrides={USER_PATH: answer(status)})
    spent = budget()
    with pytest.raises(HnFetchError) as error:
        await client(api).latest_hiring_thread(spent)
    assert error.value.code is code
    assert spent.requests_made == len(api.requests) == attempts


async def test_a_redirect_is_refused_not_followed():
    api = FakeHnApi(
        overrides={USER_PATH: answer(301, headers={"location": "https://evil.test/user.json"})}
    )
    with pytest.raises(HnFetchError) as error:
        await client(api).latest_hiring_thread(budget())
    assert error.value.code is SignalFailureCode.REDIRECT_REJECTED
    assert [url.host for url in api.requests] == [HN_API_HOST]


async def test_a_non_json_answer_is_unsupported_content():
    api = FakeHnApi(
        overrides={USER_PATH: answer(200, b"<html></html>", {"content-type": "text/html"})}
    )
    with pytest.raises(HnFetchError) as error:
        await client(api).latest_hiring_thread(budget())
    assert error.value.code is SignalFailureCode.UNSUPPORTED_CONTENT


# --- reading posts --------------------------------------------------------------------


async def test_posts_are_sorted_into_posts_removed_and_skipped():
    items = threads()
    items.update(
        {
            1: comment(1, "Acme | Engineer | Remote"),
            2: comment(2, "Globex | Designer | NYC"),
            3: comment(3, deleted=True),
            4: comment(4, dead=True),
            # 5 is unknown to the API: `null`
            6: comment(6, parent=1),  # a reply, not a post
            7: comment(70),  # answered for a different id
            8: story(8, "Not a comment"),
        }
    )
    api = FakeHnApi(items, overrides={"/v0/item/9.json": answer(200, b"{broken")})
    thread = hiring_thread()

    batch = await client(api).posts(thread, [1, 2, 3, 4, 5, 6, 7, 8, 9, 1], budget())

    assert sorted(post.item_id for post in batch.posts) == [1, 2]
    assert {post.company_name for post in batch.posts} == {"Acme", "Globex"}
    assert sorted(batch.removed) == [3, 4, 5]
    assert sorted(batch.skipped) == [6, 7, 8, 9]
    assert batch.unfetched == () and batch.stopped_by is None
    assert sorted(api.requested_item_ids()) == [1, 2, 3, 4, 5, 6, 7, 8, 9]


async def test_posts_are_read_concurrently_within_the_limit():
    items = threads() | {n: comment(n) for n in range(1, 21)}
    api = FakeHnApi(items)
    thread = hiring_thread()

    batch = await client(api, concurrency=3).posts(thread, list(range(1, 21)), budget())

    assert len(batch.posts) == 20
    assert 1 < api.max_in_flight <= 3


async def test_a_run_out_of_budget_keeps_what_it_read_and_reports_the_rest():
    items = threads() | {n: comment(n) for n in range(1, 11)}
    api = FakeHnApi(items)
    thread = hiring_thread()

    batch = await client(api, concurrency=1).posts(
        thread, list(range(1, 11)), budget(max_requests=4)
    )

    assert [post.item_id for post in batch.posts] == [1, 2, 3, 4]
    assert batch.unfetched == (5, 6, 7, 8, 9, 10)
    assert batch.stopped_by is SignalFailureCode.BUDGET_EXHAUSTED


async def test_the_first_repeating_failure_stops_new_requests():
    items = threads() | {n: comment(n) for n in range(1, 5)}
    api = FakeHnApi(items, overrides={"/v0/item/2.json": answer(429)})
    thread = hiring_thread()

    batch = await client(api, concurrency=1).posts(thread, [1, 2, 3, 4], budget())

    assert [post.item_id for post in batch.posts] == [1]
    assert batch.unfetched == (2, 3, 4)
    assert batch.stopped_by is SignalFailureCode.RATE_LIMITED
    assert api.requested_item_ids() == [1, 2]


async def test_ids_past_the_per_run_cap_wait_for_the_next_poll():
    items = threads() | {n: comment(n) for n in range(1, 4)}
    api = FakeHnApi(items)
    thread = hiring_thread()

    batch = await client(api, max_posts_per_run=2).posts(thread, [1, 2, 3], budget())

    assert sorted(post.item_id for post in batch.posts) == [1, 2]
    assert batch.unfetched == (3,)
    assert batch.stopped_by is SignalFailureCode.ITEM_LIMIT_REACHED


async def test_a_spent_deadline_makes_no_request():
    now = [0.0]
    spent = FeedBudget(max_requests=10, deadline_seconds=30.0, clock=lambda: now[0])
    now[0] = 31.0
    api = FakeHnApi()

    batch = await client(api).posts(hiring_thread(), [1, 2], spent)

    assert batch.posts == () and batch.unfetched == (1, 2)
    assert batch.stopped_by is SignalFailureCode.DEADLINE_EXCEEDED
    assert api.requests == []


async def test_no_ids_is_an_empty_batch():
    batch = await client(FakeHnApi()).posts(hiring_thread(), [], budget())
    assert (batch.posts, batch.unfetched, batch.stopped_by) == ((), (), None)


# --- budget and policy ----------------------------------------------------------------


def test_a_feed_budget_counts_requests_and_refuses_past_its_ceiling():
    spent = FeedBudget(max_requests=2, deadline_seconds=10.0, clock=lambda: 0.0)
    spent.consume_request()
    spent.consume_request()
    with pytest.raises(SignalBudgetExceededError) as error:
        spent.consume_request()
    assert (error.value.code, error.value.scope) == (
        SignalFailureCode.BUDGET_EXHAUSTED,
        BudgetScope.RUN,
    )
    assert spent.requests_made == 2


def test_a_feed_budget_refuses_after_its_deadline():
    now = [0.0]
    spent = FeedBudget(max_requests=5, deadline_seconds=10.0, clock=lambda: now[0])
    spent.consume_request()
    now[0] = 10.0
    assert spent.remaining_time() == 0.0
    with pytest.raises(SignalBudgetExceededError) as error:
        spent.consume_request()
    assert error.value.code is SignalFailureCode.DEADLINE_EXCEEDED
    assert spent.requests_made == 1


@pytest.mark.parametrize(("requests", "seconds"), [(0, 1.0), (1, 0.0), (-1, 5.0)])
def test_a_feed_budget_needs_positive_limits(requests, seconds):
    with pytest.raises(ValueError):
        FeedBudget(max_requests=requests, deadline_seconds=seconds)


def test_the_client_budget_follows_its_policy():
    spent = HnClient(policy=replace(DEFAULT_HN_POLICY, max_requests=400)).budget()
    assert spent.requests_made == 0 and spent.remaining_time() > 0


def test_the_fetch_size_cap_matches_the_parser():
    assert DEFAULT_HN_POLICY.fetch.max_response_bytes == MAX_ITEM_BYTES


@pytest.mark.parametrize(
    "fields",
    [
        {"max_requests": 0},
        {"concurrency": 0},
        {"max_thread_candidates": 0},
        {"max_posts_per_run": 0},
        {"deadline_seconds": 0},
        {"max_requests": 100},  # cannot cover 350 posts
    ],
)
def test_an_inconsistent_hn_policy_is_refused(fields):
    with pytest.raises(ValueError):
        HnIntakePolicy(**fields)
