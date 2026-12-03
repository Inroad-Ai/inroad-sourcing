from __future__ import annotations

import base64
import binascii
import json
import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.service_auth import ServiceCaller
from app.db import admin_reads
from app.schemas.internal_admin import (
    AdminCompanySummary,
    AdminOlostepAnalytics,
    AdminOlostepPoint,
    AdminOlostepTotals,
    AdminOlostepWorkload,
    AdminRunItem,
    AdminSourceItem,
    AdminSourcePage,
    AdminStats,
)
from app.services import signal_api

logger = logging.getLogger(__name__)

_RESEARCH_WORKLOAD = "research_gap_fill"
_DISCOVERY_WORKLOAD = "company_discovery"
_WORKLOADS = (_RESEARCH_WORKLOAD, _DISCOVERY_WORKLOAD)


def _run(row: dict) -> AdminRunItem:
    return AdminRunItem.model_validate(row)


async def stats(db: AsyncSession, *, start_at: datetime, end_at: datetime) -> AdminStats:
    runs = await admin_reads.run_counts(db, start_at=start_at, end_at=end_at)
    # Research summaries persist the accounting emitted by the run-scoped budgets.
    # The API consumes only counters, never prompts, responses, or provider payloads.
    rows = await admin_reads.research_usage(db, start_at=start_at, end_at=end_at)
    discovery_rows = await admin_reads.discovery_usage(db, start_at=start_at, end_at=end_at)
    first_day = start_at.astimezone(UTC).date()
    last_day = (end_at.astimezone(UTC) - timedelta(microseconds=1)).date()
    daily: dict[date, dict[str, int]] = {}
    current_day = first_day
    while current_day <= last_day:
        daily[current_day] = {
            "research_requests": 0,
            "discovery_requests": 0,
            "cache_hits": 0,
            "failures": 0,
        }
        current_day += timedelta(days=1)

    total: dict[str, int] = {
        "runs": 0,
        "budgeted_requests": 0,
        "requests": 0,
        "cache_hits": 0,
        "failures": 0,
        "searches": 0,
        "scrapes": 0,
        "query_searches": 0,
        "resolution_searches": 0,
        "documents_added": 0,
        "documents_replaced": 0,
        "duplicates_skipped": 0,
        "gaps_identified": 0,
        "refused_actions": 0,
    }
    workloads: dict[str, dict[str, int]] = {
        name: {
            "runs": 0,
            "budgeted_requests": 0,
            "requests": 0,
            "cache_hits": 0,
            "failures": 0,
        }
        for name in _WORKLOADS
    }

    def add_usage(*, created_at: datetime, usage: dict[str, Any], workload: str) -> None:
        if not usage or usage.get("provider") != "olostep":
            return
        total["runs"] += 1
        workloads[workload]["runs"] += 1
        for key in ("max_calls", "calls", "cache_hits", "failures"):
            value = max(0, int(usage.get(key) or 0))
            target = {
                "max_calls": "budgeted_requests",
                "calls": "requests",
                "cache_hits": "cache_hits",
                "failures": "failures",
            }[key]
            total[target] += value
            workloads[workload][target] += value
        for key in (
            "searches",
            "scrapes",
            "query_searches",
            "resolution_searches",
            "documents_added",
            "documents_replaced",
            "duplicates_skipped",
        ):
            total[key] += max(0, int(usage.get(key) or 0))
        total["gaps_identified"] += len(usage.get("gaps") or [])
        total["refused_actions"] += len(usage.get("refused") or [])
        bucket = daily.get(created_at.astimezone(UTC).date())
        if bucket is not None:
            request_key = (
                "research_requests" if workload == _RESEARCH_WORKLOAD else "discovery_requests"
            )
            bucket[request_key] += max(0, int(usage.get("calls") or 0))
            bucket["cache_hits"] += max(0, int(usage.get("cache_hits") or 0))
            bucket["failures"] += max(0, int(usage.get("failures") or 0))

    llm_calls = input_tokens = output_tokens = 0
    for created_at, extraction, crawl in rows:
        extraction_stats = (extraction or {}).get("stats") or {}
        augmentation = (crawl or {}).get("augmentation") or {}
        llm_calls += int(extraction_stats.get("llm_calls") or 0)
        input_tokens += int(extraction_stats.get("input_tokens") or 0)
        output_tokens += int(extraction_stats.get("output_tokens") or 0)
        add_usage(created_at=created_at, usage=augmentation, workload=_RESEARCH_WORKLOAD)
    for created_at, result in discovery_rows:
        add_usage(
            created_at=created_at,
            usage=(result or {}).get("usage") or {},
            workload=_DISCOVERY_WORKLOAD,
        )

    cache_lookups = total["cache_hits"] + total["requests"]
    cache_hit_rate = total["cache_hits"] / cache_lookups if cache_lookups else 0.0
    olostep = AdminOlostepAnalytics(
        totals=AdminOlostepTotals(**total, cache_hit_rate=cache_hit_rate),
        by_workload=[
            AdminOlostepWorkload(workload=name, **counts) for name, counts in workloads.items()
        ],
        daily=[
            AdminOlostepPoint(
                bucket_start=datetime.combine(day, time.min, tzinfo=UTC),
                **values,
            )
            for day, values in daily.items()
        ],
    )
    return AdminStats(
        runs=runs,
        sources_paused=await admin_reads.paused_source_count(db),
        olostep_requests=total["requests"],
        extraction_llm_calls=llm_calls,
        extraction_input_tokens=input_tokens,
        extraction_output_tokens=output_tokens,
        cache_hit_rate=cache_hit_rate,
        olostep=olostep,
    )


async def list_failures(
    db: AsyncSession, *, cursor: str | None, limit: int
) -> tuple[list[AdminRunItem], str | None]:
    rows = await admin_reads.failures(
        db, before=_decode_cursor(cursor) if cursor else None, limit=limit
    )
    page, extra = rows[:limit], len(rows) > limit
    return (
        [_run(row) for row in page],
        _encode_cursor(page[-1]["created_at"], page[-1]["id"]) if extra and page else None,
    )


async def sources(
    db: AsyncSession,
    *,
    provider: str | None,
    failing: bool,
    cursor: str | None,
    limit: int,
) -> AdminSourcePage:
    rows = await admin_reads.source_page(
        db,
        provider=provider,
        failing=failing,
        before=_decode_cursor(cursor) if cursor else None,
        limit=limit,
    )
    page, extra = rows[:limit], len(rows) > limit
    return AdminSourcePage(
        items=[AdminSourceItem.model_validate(row) for row in page],
        provider_rollup=await admin_reads.source_rollup(db),
        next_cursor=_encode_cursor(page[-1].updated_at, page[-1].id) if extra and page else None,
    )


async def company(db: AsyncSession, *, domain: str) -> AdminCompanySummary:
    latest, runs, people_count, signals_count = await admin_reads.company_summary(db, domain=domain)

    def out(row):
        return AdminRunItem(
            id=row.id,
            kind="research",
            domain=row.domain,
            status=row.status,
            error_code=row.error_code,
            created_at=row.created_at,
            completed_at=row.completed_at,
        )

    return AdminCompanySummary(
        domain=domain,
        latest_research=out(latest) if latest else None,
        recent_runs=[out(row) for row in runs],
        people_count=people_count,
        signals_count=signals_count,
    )


async def set_source_paused(
    db: AsyncSession,
    *,
    source_id: UUID,
    paused: bool,
    confirm: str | None = None,
    actor: UUID,
    reason: str,
) -> AdminSourceItem:
    source = await admin_reads.source_for_update(db, source_id=source_id)
    if source is None:
        raise AppError("admin_source_not_found", "Source was not found.", status_code=404)
    if paused and confirm != source.source_key:
        raise AppError("confirmation_mismatch", "Type the source key to confirm.", status_code=422)
    await admin_reads.set_source_paused(db, source=source, paused=paused)
    await db.commit()
    logger.info(
        "admin.source_pause_changed",
        extra={
            "extra_fields": {
                "source_id": str(source.id),
                "paused": paused,
                "admin_actor": str(actor),
                "admin_reason": reason,
            }
        },
    )
    return AdminSourceItem.model_validate(source)


async def scan_source(
    db: AsyncSession, *, source_id: UUID, caller: ServiceCaller, actor: UUID, reason: str
) -> str:
    source = await admin_reads.source_for_update(db, source_id=source_id)
    if source is None:
        raise AppError("admin_source_not_found", "Source was not found.", status_code=404)
    if source.paused_at is not None:
        raise AppError("admin_source_paused", "Resume the source before scanning.", status_code=409)
    run = await signal_api.start_signal_run(
        db,
        caller=caller,
        domain=source.domain,
        request_id=f"admin-source-scan-{source.id}-{uuid4()}",
    )
    logger.info(
        "admin.source_scan_queued",
        extra={
            "extra_fields": {
                "source_id": str(source.id),
                "run_id": str(run.id),
                "admin_actor": str(actor),
                "admin_reason": reason,
            }
        },
    )
    return run.request_id


def _encode_cursor(updated_at: datetime, source_id: UUID) -> str:
    raw = json.dumps([updated_at.isoformat(), str(source_id)], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value = json.loads(raw)
        when, source_id = value
        decoded = datetime.fromisoformat(when), UUID(source_id)
        if decoded[0].tzinfo is None:
            raise ValueError
        return decoded
    except (binascii.Error, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise AppError("invalid_cursor", "Not a valid cursor.", status_code=422) from exc
