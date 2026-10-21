"""Company-signal orchestration for one run (PR #7 Stage 5,
docs/signals/DESIGN.md sections 11-12).

collect() runs first-party collection, then GDELT, each in strict
isolation:

1. The provider's flag. Off -> `disabled`; nothing is touched.
2. Its fenced (domain, provider) lease. Held by a live run ->
   `skipped / collection_in_progress`. A complete collection newer than the
   provider's recollection interval -> `skipped / recently_collected`
   (lease released at once).
3. Collection, while a heartbeat renews the lease. Providers return a
   SignalBatch and never raise; an exception anyway becomes a `failed /
   unexpected_error` batch.
4. Persistence: one transaction for that provider's batch (Stage 2's
   apply_signal_batch, fenced by the lease), committed or rolled back on
   its own. A GDELT failure therefore cannot touch a committed first-party
   batch, and there is no cross-provider transaction. If the lease was lost
   (expired, or another worker took over) the write is refused whole:
   `persist_failed / lease_lost`.

GDELT depends on first-party for the company's identity: the names it
queries by come from the site's own metadata, observed by this run's
first-party collection or, failing that, the last one stored. With none
it is `skipped / identity_unavailable` - nothing was looked at, which is
never an empty result.

Failed collection never invalidates anything: a failed batch carries no
observations, so it records the attempt and nothing else. Every report
carries its outcome, codes, counters and duration; the run's verdict
(derive_collection_verdict) never reports a run that could not look as a
successful empty one. Nothing here commits the run itself - the job does."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import exception_fields
from app.core.rate_gate import RateGate
from app.core.settings import Settings
from app.db import signal_ingest as ingest_db
from app.db import signal_lease as lease_db
from app.db import signal_run as run_db
from app.db import signal_sources as sources_db
from app.db.signal_lease import Lease, LeaseLostError
from app.db.signal_run import RunClaim
from app.domain.budget import SignalBudget
from app.domain.signal_batch import CompanyIdentity, SignalBatch
from app.domain.signal_outcomes import (
    CollectionVerdict,
    PersistenceOutcome,
    ProviderOutcome,
    ProviderReport,
    ProviderStats,
    SignalPersistErrorCode,
    SkipReason,
    derive_collection_verdict,
)
from app.domain.signal_policy import DEFAULT_SIGNAL_POLICY, SignalCollectionPolicy
from app.domain.signals import SignalFailureCode, SignalProvider
from app.services.first_party_signals import (
    DiscoverFn,
    FirstPartyRequest,
    FirstPartySignalProvider,
)
from app.services.gdelt_signals import GdeltRequest, GdeltSignalProvider

logger = logging.getLogger(__name__)

# Heartbeats renew at a third of the lease or claim duration, but at least
# this often, so renewal (and lease-loss detection) is live under the
# production timings, not only in tests.
MAX_HEARTBEAT_SECONDS = 20.0
# How long a cancelled provider may spend handing its lease back.
_RELEASE_ON_CANCEL_SECONDS = 5.0

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

FP = SignalProvider.FIRST_PARTY
GD = SignalProvider.GDELT
# 2: per-provider `data` / `data_collected_at` and run-level
# `providers_collected` / `providers_reused`.
SUMMARY_SCHEMA_VERSION = 2


@dataclass(frozen=True)
class SignalFlags:
    collection: bool = False
    first_party: bool = False
    gdelt: bool = False

    @classmethod
    def from_settings(cls, settings: Settings) -> SignalFlags:
        return cls(
            collection=settings.signal_collection_enabled,
            first_party=settings.signal_provider_first_party_enabled,
            gdelt=settings.signal_provider_gdelt_enabled,
        )

    def provider_enabled(self, provider: SignalProvider) -> bool:
        if not self.collection:
            return False
        return self.first_party if provider is FP else self.gdelt

    @property
    def any_provider(self) -> bool:
        return self.collection and (self.first_party or self.gdelt)


@dataclass
class _Run:
    """One provider's report plus what the summary shows about it."""

    report: ProviderReport
    duration_ms: int = 0
    # Set when skipped as recently_collected: when the reused data was
    # collected, and whether an earlier attempt of this same run did it.
    reused_collected_at: datetime | None = None
    reused_from_this_run: bool = False


@dataclass
class SignalRunOutcome:
    verdict: CollectionVerdict
    reports: list[ProviderReport]
    summary: dict[str, Any] = field(default_factory=dict)


class CompanySignalService:
    def __init__(
        self,
        *,
        session_factory: SessionFactory,
        flags: SignalFlags,
        gate: RateGate | None = None,
        policy: SignalCollectionPolicy = DEFAULT_SIGNAL_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
        discover: DiscoverFn | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = session_factory
        self._flags = flags
        self._gate = gate
        self._policy = policy
        self._clock = clock
        self._first_party = FirstPartySignalProvider(
            policy=policy, transport=transport, discover=discover, clock=clock
        )
        self._gdelt = (
            GdeltSignalProvider(gate=gate, policy=policy, transport=transport, clock=clock)
            if gate is not None
            else None
        )

    async def collect(self, claim: RunClaim) -> SignalRunOutcome:
        domain = claim.domain
        budget = SignalBudget(self._policy)  # one request ceiling for the whole run
        runs: dict[SignalProvider, _Run] = {}

        identity: CompanyIdentity | None = None
        if self._flags.provider_enabled(FP):

            async def first_party(lease: Lease) -> SignalBatch:
                async with self._sessions() as db:
                    registered = await sources_db.load_sources(db, domain=domain, provider=FP)
                    stored = await sources_db.reusable_discovery(
                        db, domain=domain, max_age=self._policy.discovery_reuse_max_age
                    )
                request = FirstPartyRequest(
                    domain=domain, registered=tuple(registered), stored_discovery=stored
                )
                return await self._first_party.collect(request, budget)

            try:
                runs[FP], batch = await self._provider(FP, claim, first_party)
                identity = batch.company_identity if batch is not None else None
            except Exception as exc:
                runs[FP] = self._infrastructure_failure(FP, claim, exc)
        else:
            runs[FP] = _Run(ProviderReport(provider=FP, outcome=ProviderOutcome.DISABLED))

        if self._flags.provider_enabled(GD):
            try:
                runs[GD] = await self._gdelt_run(claim, budget, identity)
            except Exception as exc:
                runs[GD] = self._infrastructure_failure(GD, claim, exc)
        else:
            runs[GD] = _Run(ProviderReport(provider=GD, outcome=ProviderOutcome.DISABLED))

        reports = [runs[provider].report for provider in (FP, GD)]
        verdict = derive_collection_verdict(reports)
        return SignalRunOutcome(
            verdict=verdict,
            reports=reports,
            summary=_summary(verdict, runs, budget),
        )

    def _infrastructure_failure(
        self, provider: SignalProvider, claim: RunClaim, exc: Exception
    ) -> _Run:
        """A database or Redis error around a provider (taking its lease,
        loading its inputs) costs that provider, never the other's result or
        the run's report."""
        logger.error(
            "signals.provider_infrastructure_failed",
            extra={
                "extra_fields": {
                    "sourcing_run_id": str(claim.run_id),
                    "provider": provider.value,
                    **exception_fields(exc),
                }
            },
        )
        return _Run(_failed(provider, SignalFailureCode.UNEXPECTED_ERROR))

    async def _gdelt_run(
        self, claim: RunClaim, budget: SignalBudget, identity: CompanyIdentity | None
    ) -> _Run:
        if identity is None:
            async with self._sessions() as db:
                identity = await sources_db.load_identity(db, domain=claim.domain)
        if identity is None:
            return _Run(_skipped(GD, SkipReason.IDENTITY_UNAVAILABLE))
        if self._gdelt is None:
            # Enabled but no gate: a paced provider never runs ungated.
            return _Run(_failed(GD, SignalFailureCode.RATE_GATE_UNAVAILABLE))
        gdelt = self._gdelt
        request = GdeltRequest(
            domain=claim.domain, company_site=identity.site, company_names=identity.names
        )

        async def collect(lease: Lease) -> SignalBatch:
            return await gdelt.collect(request, budget)

        run, _ = await self._provider(GD, claim, collect)
        return run

    async def _provider(
        self,
        provider: SignalProvider,
        claim: RunClaim,
        collect: Callable[[Lease], Awaitable[SignalBatch]],
    ) -> tuple[_Run, SignalBatch | None]:
        started = time.monotonic()
        limits = self._policy.limits_for(provider)
        async with self._sessions() as db:
            acquired = await lease_db.acquire_lease(
                db,
                domain=claim.domain,
                provider=provider,
                run_id=claim.run_id,
                duration=limits.lease_duration,
                run_attempt=claim.attempt,
            )
            await db.commit()
        lease = acquired.lease
        if lease is None:
            return _Run(_skipped(provider, SkipReason.COLLECTION_IN_PROGRESS)), None
        last_complete = acquired.last_complete_at
        if (
            last_complete is not None
            and self._clock() - last_complete < limits.min_recollect_interval
        ):
            await self._release(lease)
            async with self._sessions() as db:
                same_run = await run_db.completed_in_run(
                    db, run_id=claim.run_id, domain=claim.domain, provider=provider
                )
            reused = _Run(
                _skipped(provider, SkipReason.RECENTLY_COLLECTED),
                reused_collected_at=last_complete,
                reused_from_this_run=same_run,
            )
            return reused, None

        lost = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat(lease, limits.lease_duration, lost))
        try:
            try:
                batch = await collect(lease)
            except asyncio.CancelledError:
                # Nothing was written. Hand the lease back so the next run is
                # not turned away as collection_in_progress until it expires.
                heartbeat.cancel()
                # Best effort, even if cancelled again: it expires on its own.
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(
                        asyncio.shield(self._release(lease)), _RELEASE_ON_CANCEL_SECONDS
                    )
                raise
            except Exception as exc:
                logger.error(
                    "signals.provider_crashed",
                    extra={"extra_fields": {"provider": provider.value, **exception_fields(exc)}},
                )
                batch = SignalBatch(
                    domain=claim.domain,
                    provider=provider,
                    outcome=ProviderOutcome.FAILED,
                    started_at=self._clock(),
                    failure_code=SignalFailureCode.UNEXPECTED_ERROR,
                )
        finally:
            heartbeat.cancel()

        persistence, persist_error = await self._persist(lease, batch)
        report = ProviderReport(
            provider=provider,
            outcome=batch.outcome,
            # A failed batch is persisted only as an attempt record; it has no
            # signal data, so its report says nothing was persisted - whether
            # or not the attempt record itself was saved (that is logged). A
            # failed collection is never reported as a persistence failure.
            persistence=(
                PersistenceOutcome.NOT_ATTEMPTED
                if batch.outcome is ProviderOutcome.FAILED
                else persistence
            ),
            failure_code=batch.failure_code,
            persist_error=persist_error
            if persistence is PersistenceOutcome.PERSIST_FAILED
            and batch.outcome is not ProviderOutcome.FAILED
            else None,
            stats=batch.stats,
        )
        run = _Run(report, duration_ms=int((time.monotonic() - started) * 1000))
        logger.info(
            "signals.provider_finished",
            extra={
                "extra_fields": {
                    "sourcing_run_id": str(claim.run_id),
                    "provider": provider.value,
                    "outcome": report.outcome.value,
                    "failure_code": report.failure_code.value if report.failure_code else None,
                    "persistence": report.persistence.value,
                    "persist_error": report.persist_error.value if report.persist_error else None,
                    "requests": report.stats.requests_made,
                    "candidates": report.stats.candidates,
                    "duration_ms": run.duration_ms,
                    "lease_lost": lost.is_set(),
                }
            },
        )
        return run, batch

    async def _persist(
        self, lease: Lease, batch: SignalBatch
    ) -> tuple[PersistenceOutcome, SignalPersistErrorCode | None]:
        try:
            async with self._sessions() as db:
                await ingest_db.apply_signal_batch(db, lease=lease, batch=batch, release_lease=True)
                await db.commit()
            return PersistenceOutcome.PERSISTED, None
        except Exception as exc:
            # Rolled back by leaving the session; nothing of this batch landed.
            code, sqlstate = ingest_db.classify_signal_persist_error(exc)
            logger.error(
                "signals.persist_failed",
                extra={
                    "extra_fields": {
                        "provider": batch.provider.value,
                        "error_code": code.value,
                        "error_class": type(exc).__name__,
                        "sqlstate": sqlstate,
                    }
                },
            )
            await self._release(lease)
            return PersistenceOutcome.PERSIST_FAILED, code

    async def _heartbeat(self, lease: Lease, duration: Any, lost: asyncio.Event) -> None:
        """Keep the lease alive while a provider works. If renewal fails the
        lease is lost: collection finishes, but its write will be refused."""
        current = lease
        interval = min(duration.total_seconds() / 3, MAX_HEARTBEAT_SECONDS)
        while True:
            await asyncio.sleep(interval)
            try:
                async with self._sessions() as db:
                    current = await lease_db.renew_lease(db, lease=current, duration=duration)
                    await db.commit()
            except LeaseLostError:
                lost.set()
                return
            except Exception:
                logger.warning("signals.lease_renewal_failed")  # retried next interval

    async def _release(self, lease: Lease) -> None:
        try:
            async with self._sessions() as db:
                await lease_db.release_lease(db, lease=lease)
                await db.commit()
        except Exception:
            logger.warning("signals.lease_release_failed")  # it expires on its own


def _skipped(provider: SignalProvider, reason: SkipReason) -> ProviderReport:
    return ProviderReport(provider=provider, outcome=ProviderOutcome.SKIPPED, skip_reason=reason)


def _failed(provider: SignalProvider, code: SignalFailureCode) -> ProviderReport:
    return ProviderReport(provider=provider, outcome=ProviderOutcome.FAILED, failure_code=code)


def _summary(
    verdict: CollectionVerdict, runs: dict[SignalProvider, _Run], budget: SignalBudget
) -> dict[str, Any]:
    """The run's public summary (signal_runs.summary): outcomes, codes,
    counters and durations - never content.

    `data` says where a provider's usable data comes from, so a run that
    reused an earlier collection is never mistaken for one that collected:
    `collected` (this attempt collected and persisted it), `reused_this_run`
    (an earlier attempt of this run did - a retry after a takeover),
    `reused_earlier_run` (another run, inside the recollection interval), or
    `none`."""
    providers = []
    sources: list[str] = []
    for provider, run in runs.items():
        report = run.report
        data = _data_source(run)
        sources.append(data)
        providers.append(
            {
                "provider": provider.value,
                "outcome": report.outcome.value,
                "data": data,
                "data_collected_at": run.reused_collected_at.isoformat()
                if run.reused_collected_at
                else None,
                "skip_reason": report.skip_reason.value if report.skip_reason else None,
                "failure_code": report.failure_code.value if report.failure_code else None,
                "persistence": report.persistence.value,
                "persist_error": report.persist_error.value if report.persist_error else None,
                "duration_ms": run.duration_ms,
                "stats": _stats(report.stats),
            }
        )
    return {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "collection_status": verdict.status.value,
        "requests_made": budget.requests_made,
        "providers_collected": sources.count("collected"),
        "providers_reused": sum(source.startswith("reused") for source in sources),
        "providers": providers,
    }


def _data_source(run: _Run) -> str:
    report = run.report
    if report.skip_reason is SkipReason.RECENTLY_COLLECTED:
        return "reused_this_run" if run.reused_from_this_run else "reused_earlier_run"
    if report.outcome is not ProviderOutcome.SKIPPED and report.usable:
        return "collected"
    return "none"


def _stats(stats: ProviderStats) -> dict[str, Any]:
    values = asdict(stats)
    values["limits_hit"] = [code.value for code in stats.limits_hit]
    return values
