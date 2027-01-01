"""Keeps one intake_runs row per run of each scheduled source.

`@tracked` names a cron job's source and its switch. It writes only when the
worker turned recording on (`ctx[RECORD]`), and never for a source that is
switched off. Recording never raises: a broken recorder must not stop an
intake."""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from arq.cron import CronJob
from arq.typing import WorkerCoroutine
from sqlalchemy import delete, insert, update

from app.core.database import async_session_factory
from app.core.intake_log import IntakeLog, IntakeStatus, current
from app.core.logging import exception_fields
from app.core.settings import settings
from app.domain.signal_outcomes import ProviderOutcome
from app.models.intake_run import IntakeRun

logger = logging.getLogger(__name__)

RECORD = "record_intakes"
KEEP = timedelta(days=30)
WRITE_TIMEOUT_SECONDS = 5
STOPPED = "stopped"  # the time limit, or the worker shut down

# A provider's outcome as a run status; finding no source is a clean answer.
REPORTED = {
    ProviderOutcome.DISABLED: IntakeStatus.SUCCEEDED,
    ProviderOutcome.SKIPPED: IntakeStatus.SUCCEEDED,
    ProviderOutcome.NO_SOURCES: IntakeStatus.SUCCEEDED,
    ProviderOutcome.SUCCEEDED: IntakeStatus.SUCCEEDED,
    ProviderOutcome.PARTIAL: IntakeStatus.PARTIAL,
    ProviderOutcome.FAILED: IntakeStatus.FAILED,
}


@dataclass(frozen=True)
class IntakeSource:
    key: str
    label: str
    group: str
    flag: str

    @property
    def enabled(self) -> bool:
        return bool(getattr(settings, self.flag))


def tracked(
    key: str, *, label: str, group: str, flag: str
) -> Callable[[WorkerCoroutine], WorkerCoroutine]:
    source = IntakeSource(key=str(key), label=label, group=group, flag=flag)

    def wrap(job: WorkerCoroutine) -> WorkerCoroutine:
        @functools.wraps(job)
        async def run(ctx: dict[str, Any], **kwargs: Any) -> None:
            if not ctx.get(RECORD) or not source.enabled:
                await job(ctx, **kwargs)
                return
            await _recorded(source, functools.partial(job, **kwargs), ctx)

        run.intake_source = source  # type: ignore[attr-defined]
        return run

    return wrap


def source_of(job: CronJob) -> IntakeSource | None:
    return getattr(job.coroutine, "intake_source", None)


def _worker_key() -> str:
    return f"{settings.arq_queue_name}:intakes"


async def start_recording(ctx: dict[str, Any], crons: Sequence[CronJob]) -> None:
    """Turns recording on in this worker and says which sources it schedules
    and which of those are switched on: the API may run with other settings."""
    ctx[RECORD] = True
    scheduled = {s.key: s.enabled for s in map(source_of, crons) if s is not None}
    try:
        await ctx["redis"].set(_worker_key(), json.dumps(scheduled))
    except Exception as exc:  # noqa: BLE001
        logger.warning("intake_runs.not_announced", extra={"extra_fields": exception_fields(exc)})


async def worker_sources(redis: Any) -> dict[str, bool] | None:
    """What the worker last announced; None when it never did."""
    raw = await redis.get(_worker_key())
    return json.loads(raw) if raw else None


async def _recorded(
    source: IntakeSource, job: Callable[[dict[str, Any]], Awaitable[Any]], ctx: dict[str, Any]
) -> None:
    log = IntakeLog()
    row_id = await _start(source.key)
    token = current.set(log)
    try:
        await job(ctx)
    except asyncio.CancelledError:
        log.status, log.reason = IntakeStatus.FAILED, STOPPED
        raise
    except Exception as exc:
        log.status, log.reason = IntakeStatus.FAILED, failure_code(exc)
        raise
    finally:
        current.reset(token)
        await _finish(row_id, source.key, log)


def failure_code(exc: BaseException) -> str:
    """The fetcher's own reason when there is one, else the exception's class."""
    reason = getattr(exc, "reason", None)
    return str(reason) if reason else type(exc).__name__


async def _start(key: str) -> UUID | None:
    try:
        async with asyncio.timeout(WRITE_TIMEOUT_SECONDS), async_session_factory() as db:
            row_id = await db.scalar(
                insert(IntakeRun)
                .values(source=key, status=IntakeStatus.RUNNING)
                .returning(IntakeRun.id)
            )
            await db.commit()
            return row_id
    except Exception as exc:  # noqa: BLE001
        logger.warning("intake_runs.not_recorded", extra={"extra_fields": exception_fields(exc)})
        return None


async def _finish(row_id: UUID | None, key: str, log: IntakeLog) -> None:
    if row_id is None:
        return
    now = datetime.now(UTC)
    values = {
        "status": log.status or IntakeStatus.SUCCEEDED,
        "reason": log.reason,
        "counts": log.counts,
        "finished_at": now,
    }
    try:
        async with asyncio.timeout(WRITE_TIMEOUT_SECONDS), async_session_factory() as db:
            await db.execute(update(IntakeRun).where(IntakeRun.id == row_id).values(**values))
            await db.execute(
                delete(IntakeRun).where(IntakeRun.source == key, IntakeRun.started_at < now - KEEP)
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("intake_runs.not_recorded", extra={"extra_fields": exception_fields(exc)})
