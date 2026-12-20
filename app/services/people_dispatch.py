"""The people-run dispatcher (PR #8 Stage 5, docs/people/DESIGN.md sections
11.3, 11.4 and 22.3). The only code that creates a people run or puts one on
the queue:

- `dispatch_people_run`, called by the authenticated create route, creates
  or returns the caller's run and enqueues it;
- `create_inline_run`, called by the customer search, creates the run for a
  collection that search runs itself, in its own process, and queues nothing;
- `redispatch_runs`, called by the recovery sweep, re-enqueues runs that
  already exist (`CompanyPeopleService.recover` selects them) - it never
  creates one.

A queue payload is a run id and nothing else: no domain, no caller, no
personal data. Whether the run may actually collect is decided by the job
when it runs (flags, keyring, suppression, claim, lease) - nothing here is
a substitute for those checks.

request_id idempotency is per caller: the stored key is
`<service>/<request_id>`, so one service can neither collide with nor read
another's runs, and the run row records which authenticated service asked
for it, for audit, without a schema change."""

from __future__ import annotations

import ipaddress
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.logging import exception_fields
from app.core.service_auth import ServiceCaller
from app.db import people_run as run_db
from app.db import people_suppression as ledger
from app.models.people_run import PeopleRun
from app.utils.domain import is_valid_domain, normalize_domain

logger = logging.getLogger(__name__)

JOB_NAME = "collect_company_people"
RECOVERY_INTERVAL_MINUTES = 5

# (job name, run id, arq job id) -> anything; raises if it could not enqueue.
Enqueue = Callable[[str, str, str], Awaitable[Any]]


def people_domain(raw: str) -> str:
    """A company's domain, normalized, or 422. IP literals are refused: an
    address is not a company and would aim collection at an arbitrary host."""
    normalized = normalize_domain(raw)
    if not is_valid_domain(normalized) or _is_ip_literal(normalized):
        raise AppError("invalid_domain", "Not a usable domain.", status_code=422)
    return normalized


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    return True


def run_key(caller: ServiceCaller, request_id: str) -> str:
    return f"{caller.service}/{request_id}"


def owns_run(caller: ServiceCaller, run: PeopleRun) -> bool:
    return run.request_id.startswith(f"{caller.service}/")


def caller_request_id(run: PeopleRun) -> str:
    return run.request_id.split("/", 1)[1]


def run_job_id(run_id: UUID) -> str:
    return f"people-run:{run_id}"


def recovery_job_id(run_id: UUID, tick: int) -> str:
    """Unique per run and sweep tick: racing sweeps enqueue it once per
    tick, and arq's kept result of an earlier recovery job cannot block a
    later one (as for signal runs)."""
    return f"people-recover:{run_id}:{tick}"


def sweep_tick() -> int:
    return int(time.time() // (RECOVERY_INTERVAL_MINUTES * 60))


async def dispatch_people_run(
    db: AsyncSession,
    *,
    caller: ServiceCaller,
    domain: str,
    request_id: str,
    enqueue: Enqueue,
    max_live_runs: int,
) -> tuple[PeopleRun, bool]:
    """(run, created). Idempotent on (caller, request_id); the same key for
    another domain is 409. A suppressed domain is refused before a run
    exists. At most `max_live_runs` runs are pending or running at once."""
    normalized = people_domain(domain)
    key = run_key(caller, request_id)
    existing = await run_db.get_by_request_id(db, request_id=key)
    if existing is not None:
        return _same_domain(existing, normalized), False
    if await ledger.domain_suppressed(db, normalized):
        raise AppError(
            "domain_suppressed", "This company has opted out of collection.", status_code=409
        )
    await run_db.take_dispatch_lock(db)
    if await run_db.count_live_runs(db) >= max_live_runs:
        await db.rollback()
        raise AppError(
            "people_capacity_exhausted",
            "Too many people runs are in progress; retry later.",
            status_code=429,
        )
    run, created = await run_db.create_or_get_existing(db, request_id=key, domain=normalized)
    await db.commit()
    if not created:  # a concurrent request with the same key won
        return _same_domain(run, normalized), False
    logger.info(
        "people.dispatch.accepted",
        extra={"extra_fields": {"people_run_id": str(run.id), "service_caller": caller.service}},
    )
    try:
        await enqueue(JOB_NAME, str(run.id), run_job_id(run.id))
    except Exception as exc:
        logger.error(
            "people.dispatch.failed",
            extra={"extra_fields": {"people_run_id": str(run.id), **exception_fields(exc)}},
        )
        await run_db.mark_dispatch_failed(db, run_id=run.id)
        await db.commit()
        refreshed = await run_db.get_by_id(db, run_id=run.id)
        if refreshed is None:
            raise RuntimeError("a dispatched run could not be read back") from None
        await db.refresh(refreshed)
        run = refreshed
    return run, True


async def create_inline_run(db: AsyncSession, *, request_id: str, domain: str) -> PeopleRun:
    """The run for a collection the customer search runs itself, keyed by
    `customer-search/<search id>/<domain>`. Refuses a suppressed domain before
    a run exists, like `dispatch_people_run`. Nothing is queued: the caller
    runs `CompanyPeopleService.run` at once, and a run it cannot finish is
    re-offered by the recovery sweep."""
    normalized = people_domain(domain)
    if await ledger.domain_suppressed(db, normalized):
        raise AppError(
            "domain_suppressed", "This company has opted out of collection.", status_code=409
        )
    run, _ = await run_db.create_or_get_existing(db, request_id=request_id, domain=normalized)
    await db.commit()
    return _same_domain(run, normalized)


def _same_domain(run: PeopleRun, domain: str) -> PeopleRun:
    if run.domain != domain:
        raise AppError(
            "request_id_conflict",
            "This request_id was already used for a different domain.",
            status_code=409,
        )
    return run


async def redispatch_runs(run_ids: Iterable[UUID], enqueue: Enqueue) -> int:
    """Re-enqueue existing runs selected by recovery. A duplicate is
    harmless: the job's claim no-ops on a run it cannot take."""
    tick = sweep_tick()
    enqueued = 0
    for run_id in run_ids:
        job = await enqueue(JOB_NAME, str(run_id), recovery_job_id(run_id, tick))
        enqueued += job is not None
    return enqueued
