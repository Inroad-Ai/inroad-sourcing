"""One run of the Hacker News hiring intake (DESIGN.md section 19).

1. The open thread - the newest whose final pass has not happened - or, if
   there is none, the latest "Who is hiring?" thread, adopted when new.
2. `next_poll` decides with the database clock: new posts (every 3 hours
   on days 0-2, daily to day 14), the final pass (every post once more,
   ambiguous matches retried), or nothing.
3. The thread is re-read for its post ids; the poll reads the ones it needs
   and records each post (HnPostRecorder), a few at a time.
4. The outcome is stored with the ids that were fully handled, so a post
   that failed or was not reached is read again by the next poll. The final
   pass closes the thread only when it handled every post.

A failure that would repeat for every remaining post - the budget, the
deadline, a rate limit, the database - stops new work and makes the poll
partial; nothing is lost, only deferred."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_factory
from app.core.logging import exception_fields
from app.db import hn_threads as threads_db
from app.db.transaction_limits import db_clock
from app.domain.budget import FeedBudget
from app.domain.hn_schedule import PollKind, ThreadState, ids_to_read, next_poll
from app.domain.signal_identity import ResolutionStatus
from app.domain.signal_outcomes import ProviderOutcome
from app.domain.signal_policy import DEFAULT_HN_POLICY, HnIntakePolicy
from app.domain.signals import SignalFailureCode
from app.services.hn_client import HnClient, HnFetchError
from app.services.hn_ingest import HnPostRecorder, PostRecord
from app.services.identity_matcher import MatchStopped
from app.signals.hn import HnPost, HnThread
from app.signals.hn_claims import thread_event_date

logger = logging.getLogger(__name__)


@dataclass
class IntakeReport:
    """What one run did. `poll` is None when there was nothing to do."""

    thread_id: int | None = None
    poll: PollKind | None = None
    outcome: ProviderOutcome | None = None
    failure_code: SignalFailureCode | None = None
    ids_requested: int = 0
    posts_read: int = 0
    removed: int = 0
    skipped: int = 0
    recorded: int = 0
    decided: int = 0
    resolved: int = 0
    signals: int = 0
    retired: int = 0
    unfinished: int = 0
    requests_made: int = 0
    decisions: dict[str, int] = field(default_factory=dict)

    def fail(self, code: SignalFailureCode) -> None:
        self.outcome, self.failure_code = ProviderOutcome.FAILED, code


class HnIntake:
    def __init__(
        self,
        *,
        client: HnClient,
        recorder: HnPostRecorder,
        policy: HnIntakePolicy = DEFAULT_HN_POLICY,
        sessions: Callable[[], AsyncSession] = async_session_factory,
    ) -> None:
        self._client = client
        self._recorder = recorder
        self._policy = policy
        self._sessions = sessions

    async def run(self) -> IntakeReport:
        report = IntakeReport()
        budget = self._client.budget()
        try:
            await self._run(report, budget)
        except HnFetchError as exc:
            report.fail(exc.code)
        report.requests_made = budget.requests_made
        logger.info("signals.hn.intake", extra={"extra_fields": _log_fields(report)})
        return report

    async def _run(self, report: IntakeReport, budget: FeedBudget) -> None:
        state, now = await self._open_thread()
        if state is None:
            thread = await self._client.latest_hiring_thread(budget)
            if thread is None or not await self._adopt(thread):
                return
            state, now = await self._open_thread()
            if state is None:
                return
        report.thread_id = state.thread_id
        kind = next_poll(state, now, self._policy)
        if kind is None:
            return
        report.poll = kind
        async with self._sessions() as db:
            await threads_db.start_poll(db, thread_id=state.thread_id, kind=kind, now=now)
            await db.commit()

        seen: set[int] = set()
        try:
            await self._poll(report, state, kind, budget, seen)
        except HnFetchError as exc:
            report.fail(exc.code)
        finished = report.outcome is ProviderOutcome.SUCCEEDED
        async with self._sessions() as db:
            closed_at = await db_clock(db) if finished and kind is PollKind.FINAL else None
            await threads_db.finish_poll(
                db,
                thread_id=state.thread_id,
                outcome=report.outcome or ProviderOutcome.FAILED,
                failure_code=report.failure_code,
                seen=seen,
                closed_at=closed_at,
            )
            await db.commit()

    async def _poll(
        self,
        report: IntakeReport,
        state: ThreadState,
        kind: PollKind,
        budget: FeedBudget,
        seen: set[int],
    ) -> None:
        thread = await self._client.thread(state.thread_id, budget)
        if thread is None:
            # The thread itself is gone or no longer a hiring thread.
            report.fail(SignalFailureCode.NOT_FOUND)
            return
        wanted = ids_to_read(kind, thread.item.kids, state.seen_item_ids)
        report.ids_requested = len(wanted)
        batch = await self._client.posts(thread, wanted, budget)
        report.posts_read, report.removed = len(batch.posts), len(batch.removed)
        report.skipped = len(batch.skipped)
        # Malformed items are settled for a poll of new posts, and deleted
        # ones once their removal is stored; the final pass reads every id
        # again regardless.
        seen.update(batch.skipped)
        removal_stopped = await self._remove_all(report, batch.removed, seen)

        stopped = await self._record_all(report, thread, batch.posts, kind, seen)
        report.unfinished = len(batch.unfetched) + len(batch.posts) - report.recorded
        report.failure_code = batch.stopped_by or removal_stopped or stopped
        report.outcome = (
            ProviderOutcome.SUCCEEDED if report.failure_code is None else ProviderOutcome.PARTIAL
        )

    async def _record_all(
        self,
        report: IntakeReport,
        thread: HnThread,
        posts: tuple[HnPost, ...],
        kind: PollKind,
        seen: set[int],
    ) -> SignalFailureCode | None:
        """Records posts a few at a time; the first failure that would repeat
        stops new ones. Returns that failure's code, if any."""
        budget = FeedBudget(
            max_requests=self._policy.match_max_requests,
            deadline_seconds=self._policy.match_deadline_seconds,
        )
        semaphore = asyncio.Semaphore(self._policy.record_concurrency)
        stopped: SignalFailureCode | None = None

        async def record(post: HnPost) -> None:
            nonlocal stopped
            async with semaphore:
                if stopped is not None:
                    return
                try:
                    result = await self._recorder.record(
                        post,
                        thread_event_date(post, thread),
                        budget,
                        retry_ambiguous=kind is PollKind.FINAL,
                    )
                except MatchStopped as exc:
                    stopped = stopped or exc.code
                    return
                except Exception as exc:  # noqa: BLE001 - one post must not lose the others
                    logger.warning(
                        "signals.hn.record_failed", extra={"extra_fields": exception_fields(exc)}
                    )
                    stopped = stopped or SignalFailureCode.PERSIST_FAILED
                    return
                seen.add(post.item_id)
                _count(report, result)

        await asyncio.gather(*(record(post) for post in posts))
        return stopped

    async def _remove_all(
        self, report: IntakeReport, item_ids: tuple[int, ...], seen: set[int]
    ) -> SignalFailureCode | None:
        """Posts the site reports deleted: removed, their signals retired.
        Stops at the first failure, which would repeat for the rest."""
        for item_id in item_ids:
            try:
                report.retired += await self._recorder.remove(item_id)
            except Exception as exc:  # noqa: BLE001 - the poll goes on; the removal is retried
                logger.warning(
                    "signals.hn.remove_failed", extra={"extra_fields": exception_fields(exc)}
                )
                return SignalFailureCode.PERSIST_FAILED
            seen.add(item_id)
        return None

    async def _open_thread(self) -> tuple[ThreadState | None, datetime]:
        async with self._sessions() as db:
            state = await threads_db.open_thread(db)
            now = await db_clock(db)
        return state, now

    async def _adopt(self, thread: HnThread) -> bool:
        if thread.item.time is None:
            return False
        async with self._sessions() as db:
            adopted = await threads_db.adopt(
                db, thread_id=thread.item.id, month=thread.month, posted_at=thread.item.time
            )
            await db.commit()
        return adopted


def _count(report: IntakeReport, result: PostRecord) -> None:
    report.recorded += 1
    if result.decided_now:
        report.decided += 1
    if result.decision is not None:
        report.decisions[result.decision.value] = report.decisions.get(result.decision.value, 0) + 1
        if result.decision is ResolutionStatus.RESOLVED:
            report.resolved += 1
    report.retired += result.retired
    if result.signal_id is not None:
        report.signals += 1


def _log_fields(report: IntakeReport) -> dict[str, object]:
    return {
        "thread_id": report.thread_id,
        "poll": report.poll.value if report.poll else None,
        "outcome": report.outcome.value if report.outcome else None,
        "failure_code": report.failure_code.value if report.failure_code else None,
        "ids_requested": report.ids_requested,
        "posts_read": report.posts_read,
        "recorded": report.recorded,
        "decided": report.decided,
        "resolved": report.resolved,
        "signals": report.signals,
        "retired": report.retired,
        "unfinished": report.unfinished,
        "requests_made": report.requests_made,
    }
