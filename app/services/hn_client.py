"""Reads Hacker News hiring posts - the monthly thread and job stories - from
the official API
(DESIGN.md section 19). Every request goes through SafeFetcher, pinned to
the API host, charged to the caller's budget and bounded by its deadline.
Nothing here decides which posts to read or stores anything: the intake
job passes the ids it has not seen, and persistence is its own step."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

import httpx

from app.domain.budget import FeedBudget, SignalBudgetExceededError
from app.domain.signal_policy import DEFAULT_HN_POLICY, HnIntakePolicy
from app.domain.signals import SignalFailureCode, failure_code_for_fetch, failure_code_for_status
from app.net.fetcher import FetchError, SafeFetcher
from app.signals.hn import (
    HIRING_THREAD_AUTHOR,
    HN_API_HOST,
    HnItem,
    HnParseError,
    HnPost,
    HnThread,
    hiring_thread_month,
    item_url,
    job_stories_url,
    parse_item,
    parse_item_ids,
    parse_job_post,
    parse_post,
    parse_submissions,
    user_url,
)

logger = logging.getLogger(__name__)

_ALLOWED_HOSTS = frozenset({HN_API_HOST})
_JSON = ("application/json",)

T = TypeVar("T")


class HnFetchError(Exception):
    def __init__(self, code: SignalFailureCode) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class PostBatch:
    posts: tuple[HnPost, ...]
    removed: tuple[int, ...]  # deleted, dead or unknown to the API: the post is gone
    skipped: tuple[int, ...]  # malformed, or live but not a post of the thread
    unfetched: tuple[int, ...]  # not read this run; the next poll tries again
    stopped_by: SignalFailureCode | None  # why `unfetched` is not empty


class HnClient:
    def __init__(
        self,
        *,
        policy: HnIntakePolicy = DEFAULT_HN_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._policy = policy
        self._transport = transport

    def budget(self) -> FeedBudget:
        return FeedBudget(
            max_requests=self._policy.max_requests,
            deadline_seconds=self._policy.deadline_seconds,
        )

    async def latest_hiring_thread(self, budget: FeedBudget) -> HnThread | None:
        """The newest live "Who is hiring?" thread among whoishiring's latest
        submissions, or None if there is none among them."""
        async with self._fetcher() as fetcher:
            body = await self._get(fetcher, user_url(HIRING_THREAD_AUTHOR), budget)
            submissions = _parsed(lambda: parse_submissions(body, username=HIRING_THREAD_AUTHOR))
            for item_id in submissions[: self._policy.max_thread_candidates]:
                thread = await self._thread(fetcher, item_id, budget)
                if thread is not None:
                    return thread
        return None

    async def thread(self, thread_id: int, budget: FeedBudget) -> HnThread | None:
        """A known thread re-read for its current post ids. None once it is
        no longer a live hiring thread."""
        async with self._fetcher() as fetcher:
            return await self._thread(fetcher, thread_id, budget)

    async def posts(
        self, thread: HnThread, item_ids: Sequence[int], budget: FeedBudget
    ) -> PostBatch:
        """Reads `item_ids` (the caller's choice: new ids on a poll, every id
        on the final pass). Stops starting requests at the first failure
        that would repeat - budget, deadline, rate limit, network - and
        reports the rest as unfetched rather than failing the whole batch."""
        batch = await self._read(
            item_ids, budget, lambda item: parse_post(item, thread_id=thread.item.id)
        )
        _log_batch(batch, budget, thread_id=thread.item.id)
        return batch

    async def job_story_ids(self, budget: FeedBudget) -> tuple[int, ...]:
        """The job stories HN lists now, newest first (it keeps about the last
        two months: 31 on 2026-11-14)."""
        async with self._fetcher() as fetcher:
            body = await self._get(fetcher, job_stories_url(), budget)
        return _parsed(lambda: parse_item_ids(body))

    async def job_posts(self, item_ids: Sequence[int], budget: FeedBudget) -> PostBatch:
        """Reads job stories as posts, with the same stopping rules as
        `posts`."""
        batch = await self._read(item_ids, budget, parse_job_post)
        _log_batch(batch, budget, thread_id=None)
        return batch

    async def _read(
        self,
        item_ids: Sequence[int],
        budget: FeedBudget,
        as_post: Callable[[HnItem], HnPost | None],
    ) -> PostBatch:
        wanted = list(dict.fromkeys(item_ids))[: self._policy.max_posts_per_run]
        bodies: dict[int, bytes] = {}
        stopped_by: SignalFailureCode | None = None
        semaphore = asyncio.Semaphore(self._policy.concurrency)

        async with self._fetcher() as fetcher:

            async def read(item_id: int) -> None:
                nonlocal stopped_by
                async with semaphore:
                    if stopped_by is not None:
                        return
                    try:
                        bodies[item_id] = await self._get(fetcher, item_url(item_id), budget)
                    except HnFetchError as exc:
                        stopped_by = stopped_by or exc.code

            await asyncio.gather(*(read(item_id) for item_id in wanted))

        posts, removed, skipped = _classify(bodies, as_post)
        unfetched = tuple(dict.fromkeys(i for i in item_ids if i not in bodies))
        if stopped_by is None and unfetched:
            stopped_by = SignalFailureCode.ITEM_LIMIT_REACHED
        return PostBatch(
            posts=posts,
            removed=removed,
            skipped=skipped,
            unfetched=unfetched,
            stopped_by=stopped_by,
        )

    async def _thread(
        self, fetcher: SafeFetcher, item_id: int, budget: FeedBudget
    ) -> HnThread | None:
        body = await self._get(fetcher, item_url(item_id), budget)
        item = _parsed(lambda: parse_item(body))
        month = hiring_thread_month(item) if item is not None else None
        if item is None or month is None:
            return None
        return HnThread(item=item, month=month)

    async def _get(self, fetcher: SafeFetcher, url: str, budget: FeedBudget) -> bytes:
        try:
            response = await asyncio.wait_for(
                fetcher.fetch(
                    url, budget=budget, accept_content_types=_JSON, allowed_hosts=_ALLOWED_HOSTS
                ),
                timeout=budget.remaining_time(),
            )
        except SignalBudgetExceededError as exc:
            raise HnFetchError(exc.code) from exc
        except TimeoutError as exc:
            raise HnFetchError(SignalFailureCode.DEADLINE_EXCEEDED) from exc
        except FetchError as exc:
            raise HnFetchError(failure_code_for_fetch(exc.reason)) from exc
        if not response.is_success:
            raise HnFetchError(failure_code_for_status(response.status_code))
        return response.body

    @contextlib.asynccontextmanager
    async def _fetcher(self) -> AsyncIterator[SafeFetcher]:
        fetcher = SafeFetcher(self._policy.fetch, transport=self._transport)
        try:
            yield fetcher
        finally:
            await fetcher.aclose()


def _parsed(parse: Callable[[], T]) -> T:
    try:
        return parse()
    except HnParseError as exc:
        raise HnFetchError(SignalFailureCode.MALFORMED_CONTENT) from exc


def _classify(
    bodies: dict[int, bytes], as_post: Callable[[HnItem], HnPost | None]
) -> tuple[tuple[HnPost, ...], tuple[int, ...], tuple[int, ...]]:
    """(posts, removed ids, skipped ids)."""
    posts: list[HnPost] = []
    removed: list[int] = []
    skipped: list[int] = []
    for item_id, body in bodies.items():
        try:
            item = parse_item(body)
        except HnParseError:
            skipped.append(item_id)
            continue
        if item is None or not item.is_live:
            removed.append(item_id)
            continue
        post = as_post(item)
        # An answer for a different id than asked is not trusted as either.
        if post is None or post.item_id != item_id:
            skipped.append(item_id)
        else:
            posts.append(post)
    return tuple(posts), tuple(removed), tuple(skipped)


def _log_batch(batch: PostBatch, budget: FeedBudget, *, thread_id: int | None) -> None:
    logger.info(
        "signals.hn.posts_read",
        extra={
            "extra_fields": {
                "thread_id": thread_id,
                "posts": len(batch.posts),
                "removed": len(batch.removed),
                "skipped": len(batch.skipped),
                "unfetched": len(batch.unfetched),
                "stopped_by": batch.stopped_by.value if batch.stopped_by else None,
                "requests_made": budget.requests_made,
            }
        },
    )
