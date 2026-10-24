"""arq job for a company-discovery run. Claims the run, runs
CompanyDiscoveryService under the run's Olostep budget and deadline, and
records the outcome with the claim held. Re-checks the enable flag at run
time: a job queued while enabled does nothing once disabled."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any
from uuid import UUID

from app.core.database import async_session_factory
from app.core.olostep_cache import RedisOlostepCache
from app.core.settings import settings
from app.db import company_discovery_run as discovery_db
from app.db import job_reads
from app.domain.company_discovery import (
    DEFAULT_DISCOVERY_POLICY,
    DISCOVERY_JOB_NAME,
    DISCOVERY_MAX_ATTEMPTS,
    DiscoveryErrorCode,
    DiscoveryRequest,
    discovery_job_id,
)
from app.domain.olostep import OlostepCallBudget
from app.net.olostep import OlostepClient
from app.services.company_discovery import (
    CompanyDiscoveryService,
    DiscoveryProviderUnavailable,
    result_to_dict,
)

logger = logging.getLogger(__name__)

JOB_NAME = DISCOVERY_JOB_NAME
# The service deadline plus room to record the outcome, inside the lease.
CLAIM_TTL = timedelta(minutes=3)
JOB_TIMEOUT_SECONDS = int(DEFAULT_DISCOVERY_POLICY.deadline_seconds) + 60
SWEEP_INTERVAL_MINUTES = 5
PENDING_ABANDONED_AFTER = timedelta(minutes=30)


def _sessions():
    return async_session_factory()


def _client(budget: OlostepCallBudget) -> OlostepClient:
    """Looked up at call time so the local worker can swap in a mock."""
    return OlostepClient(
        api_key=settings.olostep_api_key.get_secret_value(),
        base_url=settings.olostep_base_url,
        budget=budget,
        timeout_seconds=settings.olostep_timeout_seconds,
    )


def _request(payload: dict[str, Any]) -> DiscoveryRequest:
    return DiscoveryRequest(
        roles=tuple(payload.get("roles", [])),
        keywords=tuple(payload.get("keywords", [])),
        locations=tuple(payload.get("locations", [])),
        remote=bool(payload.get("remote", False)),
        max_candidates=int(payload.get("max_candidates", 10)),
        exclude_domains=tuple(payload.get("exclude_domains", [])),
    )


async def _known_board(provider: str, token: str) -> str | None:
    async with _sessions() as db:
        return await job_reads.domain_for_board(db, provider=provider, board_token=token)


async def discover_companies(ctx: dict[str, Any], run_id: str) -> None:
    run_uuid = UUID(run_id)
    async with _sessions() as db:
        claim = await discovery_db.claim_run(
            db, run_id=run_uuid, ttl=CLAIM_TTL, max_attempts=DISCOVERY_MAX_ATTEMPTS
        )
    if claim is None:
        logger.info("discovery.duplicate_delivery_ignored", extra={"extra_fields": {"run": run_id}})
        return

    async def fail(code: DiscoveryErrorCode, result: dict[str, Any] | None = None) -> None:
        async with _sessions() as db:
            await discovery_db.fail_run(db, claim=claim, code=code, result=result)

    if not settings.company_discovery_enabled:
        await fail(DiscoveryErrorCode.COLLECTION_DISABLED)
        return
    if not settings.olostep_api_key.get_secret_value():
        await fail(DiscoveryErrorCode.PROVIDER_UNAVAILABLE)
        return

    budget = OlostepCallBudget(settings.company_discovery_max_calls_per_run)
    client = _client(budget)
    redis = ctx.get("redis")
    service = CompanyDiscoveryService(
        search=client,
        budget=budget,
        known_board=_known_board,
        cache=RedisOlostepCache(redis) if redis is not None else None,
    )
    try:
        async with asyncio.timeout(DEFAULT_DISCOVERY_POLICY.deadline_seconds):
            result = await service.run(_request(claim.request))
    except DiscoveryProviderUnavailable:
        await fail(DiscoveryErrorCode.PROVIDER_UNAVAILABLE)
        return
    except TimeoutError:
        await fail(DiscoveryErrorCode.DEADLINE_EXCEEDED)
        return
    except Exception:
        logger.exception("discovery.failed", extra={"extra_fields": {"run": run_id}})
        await fail(DiscoveryErrorCode.UNEXPECTED_ERROR)
        raise
    finally:
        await client.aclose()
        logger.info(
            "discovery.olostep_usage",
            extra={
                "extra_fields": {"run": run_id, "attempt": claim.attempt, **service.usage.to_dict()}
            },
        )

    async with _sessions() as db:
        written = await discovery_db.complete_run(db, claim=claim, result=result_to_dict(result))
    logger.info(
        "discovery.completed" if written else "discovery.stale_result_discarded",
        extra={
            "extra_fields": {
                "run": run_id,
                "candidates": len(result.candidates),
                "hits_seen": result.hits_seen,
            }
        },
    )


async def recover_discovery_runs(ctx: dict[str, Any]) -> None:
    async with _sessions() as db:
        abandoned = await discovery_db.abandon_exhausted(db, max_attempts=DISCOVERY_MAX_ATTEMPTS)
        lost = await discovery_db.fail_lost_dispatches(db, older_than=PENDING_ABANDONED_AFTER)
        stale = await discovery_db.stale_running(db, max_attempts=DISCOVERY_MAX_ATTEMPTS, limit=100)
    for run_id, attempt in stale:
        await ctx["redis"].enqueue_job(
            JOB_NAME, str(run_id), _job_id=discovery_job_id(run_id, attempt)
        )
    if abandoned or lost or stale:
        logger.warning(
            "discovery.recovery_sweep",
            extra={
                "extra_fields": {
                    "abandoned": abandoned,
                    "dispatch_lost": lost,
                    "requeued": len(stale),
                }
            },
        )
