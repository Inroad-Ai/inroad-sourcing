"""GET-only admin endpoints under /admin/v1, for the inroad-admin service."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_OID, uuid5

from arq.constants import health_check_key_suffix, result_key_prefix
from arq.jobs import DeserializationError, Job
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_panel import queries
from app.admin_panel.access import admin_reader, read_db
from app.admin_panel.reasons import with_text
from app.admin_panel.scheduled import scheduled_jobs as read_scheduled_jobs
from app.admin_panel.schemas import (
    CompaniesOut,
    CompanyItemOut,
    CompanyOut,
    JobRunOut,
    JobsOut,
    JobSummaryOut,
    QueueOut,
    RunsOut,
    SourcesOut,
    StatusOut,
)
from app.admin_panel.sources import every_source
from app.core.errors import AppError
from app.core.redis import get_redis_pool
from app.core.settings import settings
from app.db import company_catalog as catalog_db
from app.jobs import intake_runs
from app.jobs.scheduled import ScheduledJobsOut
from app.net import web_access
from app.services import company_catalog

# The caller check is on the router, so no route here can be added without it.
router = APIRouter(prefix="/admin/v1", tags=["admin"], dependencies=[Depends(admin_reader)])
_SERVICE = "inroad-sourcing"
_MAX_RESULT_KEYS = 3000
_MAX_RECENT = 200
_DOMAIN = r"^[^\s/?#,]{3,253}$"


@router.get("/scheduled-jobs", response_model=ScheduledJobsOut)
async def scheduled_jobs(db: AsyncSession = Depends(read_db)) -> ScheduledJobsOut:
    try:
        return await read_scheduled_jobs(db, get_redis_pool())
    except (RedisError, OSError, TimeoutError, ValueError):
        raise AppError(
            "schedule_unavailable", "Scheduled job data could not be read.", status_code=503
        ) from None


def _flags() -> dict[str, bool]:
    return {
        name: bool(getattr(settings, name))
        for name in sorted(type(settings).model_fields)
        if name.endswith("_enabled")
    }


def _worker_functions() -> tuple[set[str], set[str]]:
    from app.jobs.worker import WorkerSettings

    jobs = {getattr(f, "name", getattr(f, "__name__", "")) for f in WorkerSettings.functions}
    crons = {c.name for c in WorkerSettings.cron_jobs}
    return jobs, crons


@router.get("/status", response_model=StatusOut)
async def status() -> StatusOut:
    redis = get_redis_pool()
    queue = settings.arq_queue_name
    oldest = await redis.zrange(queue, 0, 0, withscores=True)
    now_ms = datetime.now(UTC).timestamp() * 1000
    return StatusOut(
        service=_SERVICE,
        queues=[
            QueueOut(
                service=_SERVICE,
                queue=queue,
                waiting=int(await redis.zcard(queue)),
                oldest_waiting_seconds=max((now_ms - oldest[0][1]) / 1000, 0) if oldest else None,
                in_progress=None,
                worker_heartbeat=bool(await redis.exists(f"{queue}{health_check_key_suffix}")),
            )
        ],
    )


async def _recent_jobs(known: set[str], crons: set[str], start: datetime) -> list[JobRunOut]:
    """Newest first. Other services may keep their results in the same Redis,
    so only results from this service's queue count."""
    redis = get_redis_pool()
    recent: list[JobRunOut] = []
    seen = 0
    async for key in redis.scan_iter(match=f"{result_key_prefix}*", count=500):
        seen += 1
        if seen > _MAX_RESULT_KEYS:
            break
        job_id = (key.decode() if isinstance(key, bytes) else key)[len(result_key_prefix) :]
        try:
            info = await Job(job_id, redis).result_info()
        except DeserializationError:  # another service's classes: not ours to read
            continue
        if info is None or info.queue_name != settings.arq_queue_name:
            continue
        if info.function not in known or info.start_time < start:
            continue
        recent.append(
            JobRunOut(
                # arq has no row id: the same job try always gets the same one.
                id=uuid5(NAMESPACE_OID, f"{_SERVICE}:{job_id}:{info.start_time.isoformat()}"),
                service=_SERVICE,
                function=info.function,
                job_id=job_id,
                job_try=info.job_try or 1,
                is_cron=info.function in crons,
                status="succeeded" if info.success else "failed",
                enqueued_at=info.enqueue_time,
                started_at=info.start_time,
                finished_at=info.finish_time,
                duration_ms=int((info.finish_time - info.start_time).total_seconds() * 1000),
                error=None if info.success else type(info.result).__name__,
            )
        )
    return sorted(recent, key=lambda row: row.started_at, reverse=True)


@router.get("/jobs", response_model=JobsOut)
async def jobs(days: int = Query(7, ge=1, le=90), is_cron: bool | None = None) -> JobsOut:
    """Recent worker jobs, from the results arq keeps in Redis (about an hour
    per job), plus every job and cron the worker defines, run or not."""
    functions, crons = _worker_functions()
    recent = await _recent_jobs(functions | crons, crons, datetime.now(UTC) - timedelta(days=days))
    by_function = {
        name: JobSummaryOut(service=_SERVICE, function=name, is_cron=name in crons)
        for name in sorted(functions | crons)
    }
    if is_cron is not None:
        by_function = {name: item for name, item in by_function.items() if item.is_cron == is_cron}
        recent = [row for row in recent if row.is_cron == is_cron]
    # A cron with keep_result=0 has no history here. Only actual retained
    # results may describe it; the scheduled-jobs endpoint owns full coverage.
    present = {row.function for row in recent}
    by_function = {
        name: item for name, item in by_function.items() if not item.is_cron or name in present
    }
    for row in recent:
        item = by_function[row.function]
        item.runs += 1
        if item.last_started_at is None:
            item.last_started_at, item.last_status = row.started_at, row.status
        if row.status == "failed":
            item.failed += 1
            item.last_error = item.last_error or row.error
        elif item.last_success_at is None:
            item.last_success_at = row.finished_at
    return JobsOut(
        jobs=list(by_function.values()),
        recent=recent[:_MAX_RECENT],
        kept_for="arq results, about 1 hour",
    )


@router.get("/runs", response_model=RunsOut)
async def runs(
    days: int = Query(7, ge=1, le=90), db: AsyncSession = Depends(read_db)
) -> dict[str, Any]:
    start = datetime.now(UTC) - timedelta(days=days)
    tables = [
        {
            "table": table,
            "label": label,
            **await queries.run_stats(db, table, start),
            "recent": await queries.recent_runs(db, table, 10),
        }
        for table, label in queries.RUN_TABLES.items()
    ]
    return {"days": days, "tables": tables}


async def _week(db: AsyncSession, table: str, label: str, start: datetime) -> dict[str, Any]:
    return {
        "table": table,
        "label": label,
        **await queries.run_stats(db, table, start),
        "reasons": with_text(await queries.run_reasons(db, table, start)),
    }


@router.get("/sources", response_model=SourcesOut)
async def sources(db: AsyncSession = Depends(read_db)) -> dict[str, Any]:
    now = datetime.now(UTC)
    week_ago = now - timedelta(days=7)
    providers = await web_access.provider_status(get_redis_pool())
    return {
        "checked_at": now,
        "flags": _flags(),
        "registers": await queries.registers(db),
        "intakes": [
            {"table": table, "label": label, **await queries.intake(db, table, column, where)}
            for table, label, column, where in queries.INTAKES
        ],
        "investors": await queries.investor_reads(db),
        "hn_threads": await queries.hn_threads(db),
        "quotas": await queries.quotas(db),
        "web_providers": [p.__dict__ for p in providers],
        "web_usage": await web_access.provider_history(get_redis_pool()),
        "web_search_daily_cap": settings.web_search_daily_cap,
        "web_search_order": settings.web_search_providers,
        "web_read_order": settings.web_read_providers,
        "runs_7d": [
            await _week(db, table, label, week_ago) for table, label in queries.RUN_TABLES.items()
        ],
        "sources_7d": await every_source(
            db, week_ago, await intake_runs.worker_sources(get_redis_pool())
        ),
    }


@router.get("/companies", response_model=CompaniesOut)
async def companies(
    q: str | None = Query(None, min_length=2, max_length=100),
    domains: str | None = Query(None, max_length=6000),
    cursor: str | None = Query(None, pattern=_DOMAIN),
    limit: int = Query(25, ge=1, le=100),
    db: AsyncSession = Depends(read_db),
) -> CompaniesOut:
    """A search by `q`, or what is held for up to 100 comma-separated `domains`."""
    if domains:
        wanted = [d.strip().lower() for d in domains.split(",") if d.strip()][:100]
        rows = await queries.directory(db, wanted)
        return CompaniesOut(items=[CompanyItemOut(**row) for row in rows], next_cursor=None)
    if not q:
        raise HTTPException(status_code=422, detail="Give q or domains")
    found = await company_catalog.search(
        db, q=q, country=None, source=None, hiring=False, cursor=cursor, limit=limit
    )
    items = [
        CompanyItemOut(
            domain=item.domain,
            names=[item.name],
            sources=item.sources,
            country=item.country,
            hiring=item.open_jobs > 0,
        )
        for item in found.items
    ]
    return CompaniesOut(items=items, next_cursor=found.next_cursor)


@router.get("/companies/{domain}", response_model=CompanyOut)
async def company(
    domain: str = Path(..., pattern=_DOMAIN), db: AsyncSession = Depends(read_db)
) -> dict[str, Any]:
    domain = domain.lower()
    leads = await catalog_db.leads(db, domain)
    extras = await queries.company_extras(db, domain)
    return {
        "domain": domain,
        "names": list(dict.fromkeys(lead["company_name"] for lead in leads)),
        "lead_sources": sorted({lead["source"] for lead in leads}),
        # Whole counts: the catalog's own lists stop at 20 jobs and 10 signals.
        "open_jobs": extras["postings"]["open"],
        "signals": next(s["rows"] for s in extras["sources"] if s["key"] == "signals"),
        **extras,
    }
