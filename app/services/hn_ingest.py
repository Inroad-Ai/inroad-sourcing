"""Records Hacker News hiring posts (DESIGN.md section 19): each post as a
source item with its revision, the company it mentions, a decision about
which domain that is, and - only for a resolved decision - a hiring signal
for that domain.

Two short transactions per post, never one held across the network: the
first stores the post and its mention and reads the mention's current
decision; then, only when there is none yet (or the caller asks to retry an
ambiguous one), the matcher decides; the second stores a new decision and,
for a resolved one, the signal. A crash between them leaves a stored post
with no decision, which the next pass decides. Reading a post again
re-observes its signal - the observation window widens, nothing is
duplicated - and an edit is a new revision whose mention is decided anew."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_factory
from app.db import signal_identity as identity_db
from app.db.signal_ingest import ApplyTally, SourceHead, observe_claim, observe_source
from app.db.transaction_limits import bound_waits, db_clock
from app.domain.budget import FeedBudget
from app.domain.job_board import DEFAULT_PERSISTENCE_POLICY, PersistencePolicy
from app.domain.signal_identity import Mention, Resolution, ResolutionStatus
from app.domain.signals import SourceItem
from app.services.identity_matcher import MatchResult
from app.signals.hn import HnPost
from app.signals.hn_claims import hiring_claim, mention_of, source_of


class MentionMatcher(Protocol):
    async def match(self, mention: Mention, budget: FeedBudget) -> MatchResult: ...


@dataclass(frozen=True)
class PostRecord:
    stored: bool  # False only for a post with no header to title it
    decision: ResolutionStatus | None  # None when the post names no company
    decided_now: bool
    signal_id: UUID | None


@dataclass(frozen=True)
class _Stored:
    source: SourceItem
    head: SourceHead
    mention: Mention | None
    mention_id: UUID | None
    current: Resolution | None


class HnPostRecorder:
    def __init__(
        self,
        *,
        matcher: MentionMatcher,
        sessions: Callable[[], AsyncSession] = async_session_factory,
        persistence: PersistencePolicy = DEFAULT_PERSISTENCE_POLICY,
    ) -> None:
        self._matcher = matcher
        self._sessions = sessions
        self._persistence = persistence

    async def record(
        self, post: HnPost, budget: FeedBudget, *, retry_ambiguous: bool = False
    ) -> PostRecord:
        """Raises MatchStopped when the budget or deadline runs out before a
        needed decision: the post is stored, its decision is left for the
        next pass."""
        stored = await self._store(post)
        if stored is None:
            return PostRecord(stored=False, decision=None, decided_now=False, signal_id=None)
        if stored.mention is None or stored.mention_id is None:
            return PostRecord(stored=True, decision=None, decided_now=False, signal_id=None)

        decision = stored.current
        decided_now = decision is None or (
            retry_ambiguous and decision.status is ResolutionStatus.AMBIGUOUS
        )
        if decided_now:
            decision = (await self._matcher.match(stored.mention, budget)).resolution
        assert decision is not None
        signal_id = None
        if decided_now or decision.status is ResolutionStatus.RESOLVED:
            signal_id = await self._decide(post, stored, decision, record=decided_now)
        return PostRecord(
            stored=True, decision=decision.status, decided_now=decided_now, signal_id=signal_id
        )

    async def _store(self, post: HnPost) -> _Stored | None:
        async with self._sessions() as db:
            await bound_waits(db, self._persistence)
            now = await db_clock(db)
            source = source_of(post, observed_at=now)
            if source is None:
                return None
            head = await observe_source(db, source, attempt_id=None, now=now, tally=ApplyTally())
            mention = mention_of(post)
            mention_id = current = None
            if mention is not None:
                mention_id = await identity_db.record_mention(
                    db, source_item_id=head.item_id, revision_id=head.revision_id, mention=mention
                )
                stored = await identity_db.current_resolution(db, mention_id=mention_id)
                current = stored.resolution if stored else None
            await db.commit()
        return _Stored(source, head, mention, mention_id, current)

    async def _decide(
        self, post: HnPost, stored: _Stored, decision: Resolution, *, record: bool
    ) -> UUID | None:
        assert stored.mention_id is not None
        async with self._sessions() as db:
            await bound_waits(db, self._persistence)
            if record:
                await identity_db.record_resolution(
                    db, mention_id=stored.mention_id, resolution=decision
                )
            signal_id = None
            if decision.status is ResolutionStatus.RESOLVED:
                signal_id = await observe_claim(
                    db,
                    hiring_claim(post, stored.source, decision),
                    stored.head,
                    attempt_id=None,
                    run_id=None,
                    tally=ApplyTally(),
                )
            await db.commit()
        return signal_id
