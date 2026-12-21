"""People collection orchestration (PR #8 Stage 4). Worker-independent: the
arq job (Stage 5) will be a thin call to CompanyPeopleService.run. See
docs/people/DESIGN.md section 21.

One run, one domain, one provider (first-party):

1. Claim the run atomically (people_run.claim_run): a duplicate or late
   delivery, a finished run, or one whose attempts are exhausted gets None
   and does nothing. While working, a heartbeat renews the claim; losing it
   cancels the work, and the run is never finished by this worker.
2. Before any request: the suppression keyring must cover the ledger (fail
   closed, `suppression_unavailable`) and the domain must not be
   suppressed (`domain_suppressed`, zero requests).
3. The fenced (domain, provider) lease, tied to this claim's attempt. A
   live lease elsewhere is `skipped / collection_in_progress`; a complete
   collection inside the recollection interval is
   `skipped / recently_collected`. A lease heartbeat renews it during
   collection; losing it cancels the collection, and nothing is written.
4. The provider, within the run budget and deadline, given this attempt's
   ObservationAttestor (D21): the attempt's in-memory key, opened here -
   the only place one is opened - for (run, claim attempt, lease epoch),
   and closed when the attempt ends, however it ends.
5. Persistence through the Stage 2 boundary (apply_people_batch) in its
   own transaction, with the same attestor: suppression is re-checked
   there under the write lock, the lease epoch is re-verified, and a page
   counts as a qualifying observation only if its attestation verifies, so
   a stale worker, a suppression added mid-run or a forged, replayed or
   re-stamped batch cannot land absence evidence.
6. The run's verdict (derive_people_verdict), fenced on the claim.

Failure and partial collections never remove anything: a failed batch
carries no pages, and only confident pages of a partial batch can record
absences (app/people/extract.PageCompleteness). Cancellation at any point
leaves the claim to expire; recover() then re-offers the run, and a retry
starts over under a new claim attempt and lease epoch.

Logs and run fields carry ids, codes and counts only."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import exception_fields
from app.db import people_hints
from app.db import people_lease as lease_db
from app.db import people_run as run_db
from app.db import people_suppression as ledger
from app.db.people_errors import classify_people_persist_error
from app.db.people_ingest import PeopleApplyReport, apply_people_batch
from app.domain.people import PeopleProvider
from app.domain.people_attestation import (
    AttemptIdentity,
    ObservationAttestor,
    open_attempt_attestor,
)
from app.domain.people_budget import PeopleBudget
from app.domain.people_outcomes import (
    PeopleCollectionStatus,
    PeopleCollectionVerdict,
    PeopleFailureCode,
    PeoplePersistenceOutcome,
    PeoplePersistErrorCode,
    PeopleProviderOutcome,
    PeopleProviderReport,
    PeopleRunErrorCode,
    PeopleSkipReason,
    derive_people_verdict,
)
from app.domain.people_policy import DEFAULT_PEOPLE_POLICY, PeopleCollectionPolicy
from app.domain.people_suppression import Keyring, SuppressionUnavailableError
from app.services.first_party_people import FirstPartyPeopleProvider, PeopleCollection

logger = logging.getLogger(__name__)

FP = PeopleProvider.FIRST_PARTY
CLAIM_TTL = timedelta(minutes=10)
MAX_ATTEMPTS = 3
RUN_TIMEOUT_SECONDS = 120.0
# Time a cancelled run may still take to unwind: the longest uninterruptible
# step (parsing one maximum-size page, measured at about 2.2 s) plus a
# database rollback. DESIGN.md section 22.2.
CANCELLATION_ALLOWANCE_SECONDS = 30.0
PENDING_GRACE = timedelta(minutes=15)
RECOVERY_LIMIT = 100

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@dataclass(frozen=True)
class PeopleRunOutcome:
    run_id: UUID
    attempt: int
    verdict: PeopleCollectionVerdict
    report: PeopleProviderReport | None = None
    applied: PeopleApplyReport | None = None
    finished: bool = True  # False when the claim was lost before finishing


@dataclass(frozen=True)
class PeopleRecovery:
    abandoned: int
    rerun: tuple[UUID, ...]


class _ClaimLost(Exception):
    pass


class CompanyPeopleService:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        keyring: Keyring,
        provider: FirstPartyPeopleProvider | None = None,
        policy: PeopleCollectionPolicy = DEFAULT_PEOPLE_POLICY,
        claim_ttl: timedelta = CLAIM_TTL,
        max_attempts: int = MAX_ATTEMPTS,
        run_timeout_seconds: float = RUN_TIMEOUT_SECONDS,
        cancellation_allowance_seconds: float = CANCELLATION_ALLOWANCE_SECONDS,
    ) -> None:
        # The timing invariant that makes the fences sufficient on their own:
        # every protected operation (claim -> finish, lease -> persistence
        # fence check) ends, cancellation included, before the claim or the
        # lease can expire. The heartbeats are then defense in depth only.
        bound = run_timeout_seconds + cancellation_allowance_seconds
        lease_seconds = policy.limits_for(FP).lease_duration.total_seconds()
        if bound > lease_seconds or bound > claim_ttl.total_seconds():
            raise ValueError(
                "run timeout plus cancellation must fit inside the lease and claim TTLs"
            )
        self._sessions = session_factory
        self._keyring = keyring
        self._policy = policy
        self._limits = policy.limits_for(FP)
        self._provider = provider or FirstPartyPeopleProvider(policy=policy)
        self._claim_ttl = claim_ttl
        self._max_attempts = max_attempts
        self._run_timeout = run_timeout_seconds

    # --- run -----------------------------------------------------------------------------

    async def run(self, run_id: UUID) -> PeopleRunOutcome | None:
        async with self._sessions() as db:
            claim = await run_db.claim_run(
                db, run_id=run_id, ttl=self._claim_ttl, max_attempts=self._max_attempts
            )
            await db.commit()
        if claim is None:
            return None  # finished, held by a live claim, or exhausted

        work = asyncio.create_task(self._collect(claim))
        heartbeat = asyncio.create_task(
            _heartbeat(self._claim_ttl / 3, lambda: self._renew_claim(claim), work)
        )
        try:
            outcome = await asyncio.wait_for(asyncio.shield(work), timeout=self._run_timeout)
        except TimeoutError:
            await _cancel(work)
            return await self._fail(claim, PeopleRunErrorCode.UNEXPECTED_ERROR)
        except asyncio.CancelledError:
            await _cancel(work)
            if _failed_with(heartbeat, _ClaimLost):
                # The claim was taken over or expired: stop, finish nothing.
                return PeopleRunOutcome(
                    claim.run_id,
                    claim.attempt,
                    _failed(PeopleRunErrorCode.UNEXPECTED_ERROR),
                    finished=False,
                )
            raise  # cancelled from outside: the claim expires, recover() re-offers it
        except Exception as exc:
            logger.error(
                "people.run.unexpected_error",
                extra={"extra_fields": {"people_run_id": str(run_id), **exception_fields(exc)}},
            )
            return await self._fail(claim, PeopleRunErrorCode.UNEXPECTED_ERROR)
        finally:
            await _cancel(heartbeat)
        return await self._finish(claim, outcome)

    async def _collect(self, claim: run_db.PeopleRunClaim) -> PeopleRunOutcome:
        domain = claim.domain
        async with self._sessions() as db:
            try:
                self._keyring.require_versions(await ledger.versions_in_use(db))
            except SuppressionUnavailableError:
                return _outcome(claim, _failed(PeopleRunErrorCode.SUPPRESSION_UNAVAILABLE))
            if await ledger.domain_suppressed(db, domain):
                return _outcome(claim, _failed(PeopleRunErrorCode.DOMAIN_SUPPRESSED))
            acquired = await lease_db.acquire_lease(
                db,
                domain=domain,
                provider=FP,
                run_id=claim.run_id,
                duration=self._limits.lease_duration,
                run_attempt=claim.attempt,
            )
            await db.commit()
        if acquired.lease is None:
            return self._skipped(claim, PeopleSkipReason.COLLECTION_IN_PROGRESS)
        lease = acquired.lease
        acquired_at = lease.expires_at - self._limits.lease_duration  # the database clock
        if (
            acquired.last_complete_at is not None
            and acquired_at - acquired.last_complete_at < self._limits.min_recollect_interval
        ):
            await self._release(lease)
            return self._skipped(claim, PeopleSkipReason.RECENTLY_COLLECTED)

        attestor = open_attempt_attestor(
            AttemptIdentity(
                run_id=claim.run_id, claim_attempt=claim.attempt, lease_epoch=lease.epoch
            )
        )
        try:
            try:
                collection = await self._collect_under_lease(lease, attestor)
            except lease_db.PeopleLeaseLostError:
                report = PeopleProviderReport(
                    FP,
                    PeopleProviderOutcome.FAILED,
                    failure_code=PeopleFailureCode.PERSIST_FAILED,
                    persistence=PeoplePersistenceOutcome.PERSIST_FAILED,
                    persist_error=PeoplePersistErrorCode.LEASE_LOST,
                )
                return _outcome(claim, derive_people_verdict([report]), report)
            except BaseException:
                await self._release(lease)
                raise
            return await self._persist(claim, lease, collection, attestor)
        finally:
            attestor.close()  # the key dies with the attempt

    async def _collect_under_lease(
        self, lease: lease_db.PeopleLease, attestor: ObservationAttestor
    ) -> PeopleCollection:
        """Hints and the provider, under the lease heartbeat."""

        async def collect() -> PeopleCollection:
            async with self._sessions() as db:
                hints = await people_hints.load_hints(
                    db, domain=lease.domain, max_discovery_age=self._policy.stored_discovery_max_age
                )
            budget = PeopleBudget(self._policy)
            return await self._provider.collect(
                domain=lease.domain, budget=budget, hints=hints, attestor=attestor
            )

        work = asyncio.create_task(collect())
        current = [lease]

        async def renew() -> None:
            async with self._sessions() as db:
                current[0] = await lease_db.renew_lease(
                    db, lease=current[0], duration=self._limits.lease_duration
                )
                await db.commit()

        heartbeat = asyncio.create_task(_heartbeat(self._limits.lease_duration / 3, renew, work))
        try:
            return await work
        except asyncio.CancelledError:
            if _failed_with(heartbeat, lease_db.PeopleLeaseLostError):
                # Taken over or expired mid-collection: nothing may be written.
                raise lease_db.PeopleLeaseLostError(
                    lease_db.PeopleLeaseLostReason.EXPIRED
                ) from None
            raise
        finally:
            await _cancel(heartbeat)

    async def _persist(
        self,
        claim: run_db.PeopleRunClaim,
        lease: lease_db.PeopleLease,
        collection: PeopleCollection,
        attestor: ObservationAttestor,
    ) -> PeopleRunOutcome:
        report = collection.report
        applied: PeopleApplyReport | None = None
        persistence = PeoplePersistenceOutcome.PERSISTED
        error: PeoplePersistErrorCode | None = None
        try:
            async with self._sessions() as db:
                try:
                    applied = await apply_people_batch(
                        db,
                        lease=lease,
                        batch=collection.batch,
                        report=report,
                        keyring=self._keyring,
                        attestor=attestor,
                        release_lease=True,
                    )
                    await db.commit()
                except BaseException:
                    await db.rollback()
                    raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error, sqlstate = classify_people_persist_error(exc)
            persistence = PeoplePersistenceOutcome.PERSIST_FAILED
            logger.warning(
                "people.run.persist_failed",
                extra={
                    "extra_fields": {
                        "people_run_id": str(claim.run_id),
                        "code": error.value,
                        "sqlstate": sqlstate,
                    }
                },
            )
            await self._release(lease)
        if report.outcome is not PeopleProviderOutcome.FAILED:
            report = replace(report, persistence=persistence, persist_error=error)
        elif error is not None:
            report = replace(
                report, persistence=PeoplePersistenceOutcome.PERSIST_FAILED, persist_error=error
            )
        return _outcome(claim, derive_people_verdict([report]), report, applied)

    def _skipped(self, claim: run_db.PeopleRunClaim, reason: PeopleSkipReason) -> PeopleRunOutcome:
        report = PeopleProviderReport(FP, PeopleProviderOutcome.SKIPPED, skip_reason=reason)
        return _outcome(claim, derive_people_verdict([report]), report)

    # --- run state ---------------------------------------------------------------------------

    async def _renew_claim(self, claim: run_db.PeopleRunClaim) -> None:
        async with self._sessions() as db:
            try:
                await run_db.renew_claim(db, claim=claim, ttl=self._claim_ttl)
            except run_db.PeopleRunClaimLostError:
                raise _ClaimLost() from None
            await db.commit()

    async def _finish(
        self, claim: run_db.PeopleRunClaim, outcome: PeopleRunOutcome
    ) -> PeopleRunOutcome:
        try:
            async with self._sessions() as db:
                if outcome.verdict.status is PeopleCollectionStatus.FAILED:
                    assert outcome.verdict.run_error_code is not None
                    await run_db.fail_run(db, claim=claim, code=outcome.verdict.run_error_code)
                else:
                    await run_db.finish_run(db, claim=claim, verdict=outcome.verdict)
                await db.commit()
        except run_db.PeopleRunClaimLostError:
            return replace(outcome, finished=False)
        self._log(outcome)
        return outcome

    async def _fail(
        self, claim: run_db.PeopleRunClaim, code: PeopleRunErrorCode
    ) -> PeopleRunOutcome:
        return await self._finish(claim, _outcome(claim, _failed(code)))

    async def _release(self, lease: lease_db.PeopleLease) -> None:
        with contextlib.suppress(Exception):
            async with self._sessions() as db:
                await lease_db.release_lease(db, lease=lease)
                await db.commit()

    def _log(self, outcome: PeopleRunOutcome) -> None:
        report = outcome.report
        logger.info(
            "people.run.finished",
            extra={
                "extra_fields": {
                    "people_run_id": str(outcome.run_id),
                    "attempt": outcome.attempt,
                    "collection_status": outcome.verdict.status.value,
                    "run_error_code": (
                        outcome.verdict.run_error_code.value
                        if outcome.verdict.run_error_code
                        else None
                    ),
                    "provider_outcome": report.outcome.value if report else None,
                    "people_written": outcome.applied.people_written if outcome.applied else 0,
                }
            },
        )

    # --- recovery ------------------------------------------------------------------------------

    async def recover(self) -> PeopleRecovery:
        """Abandon runs that keep dying; return the stale ones to re-run.
        The dispatcher (Stage 5) re-enqueues them; run() no-ops on any that
        a live worker still holds."""
        async with self._sessions() as db:
            abandoned = await run_db.abandon_exhausted_runs(db, max_attempts=self._max_attempts)
            stale = await run_db.stale_runs(db, pending_grace=PENDING_GRACE, limit=RECOVERY_LIMIT)
            await db.commit()
        return PeopleRecovery(abandoned=abandoned, rerun=tuple(run.run_id for run in stale))


def _failed(code: PeopleRunErrorCode) -> PeopleCollectionVerdict:
    return PeopleCollectionVerdict(PeopleCollectionStatus.FAILED, code)


def _outcome(
    claim: run_db.PeopleRunClaim,
    verdict: PeopleCollectionVerdict,
    report: PeopleProviderReport | None = None,
    applied: PeopleApplyReport | None = None,
) -> PeopleRunOutcome:
    return PeopleRunOutcome(claim.run_id, claim.attempt, verdict, report, applied)


async def _heartbeat(
    interval: timedelta, renew: Callable[[], Awaitable[None]], work: asyncio.Task[Any]
) -> None:
    """Renew every `interval`; if renewal fails, cancel the work and re-raise
    so the owner can tell a lost claim/lease from an ordinary cancellation."""
    seconds = max(interval.total_seconds(), 0.01)
    while not work.done():
        await asyncio.sleep(seconds)
        if work.done():
            return
        try:
            await renew()
        except BaseException:
            work.cancel()
            raise


async def _cancel(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    with contextlib.suppress(BaseException):
        await task


def _failed_with(task: asyncio.Task[Any], kind: type[BaseException]) -> bool:
    return task.done() and not task.cancelled() and isinstance(task.exception(), kind)
