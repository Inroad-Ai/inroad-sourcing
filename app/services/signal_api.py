"""Business logic behind /v1/company-signals (PR #7 Stage 5): requesting a
collection run, reading a run, and reading a company's signals. The HTTP
layer (app/api/company_signals.py) only parses and returns.

Conventions follow the research-run endpoints: domains are normalized and
validated (422 `invalid_domain`); request_id is idempotent (the same id and
domain returns the existing run; a different domain is 409); a failed
enqueue marks the run `dispatch_failed`; errors use the one AppError shape.
Every route needs an A-03 service token (app/api/company_signals.py): runs
belong to the calling service - request_id is stored as
"<service>/<request_id>", the same no-migration scheme as people runs, and
another service's run is a 404. Signals themselves are per-domain public
data, readable by any authorized reader.

Requests are refused (503) while collection or every provider is disabled.
That is a courtesy, not the safety mechanism: the job re-checks the flags
when it runs, so a run accepted before a flag was turned off collects
nothing."""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import logging
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.caller_quota import (
    CallerQuota,
    QuotaExceededError,
    QuotaLimit,
    QuotaUnavailableError,
)
from app.core.errors import AppError
from app.core.logging import exception_fields
from app.core.redis import get_redis_pool
from app.core.service_auth import ServiceCaller
from app.core.settings import settings
from app.db import hn_threads as hn_threads_db
from app.db import signal_reads as reads_db
from app.db import signal_run as run_db
from app.domain.signal_freshness import (
    CurrencyAssessment,
    CurrencyInput,
    assess_currency,
    currency_bounds,
)
from app.domain.signal_lifecycle import SignalLifecycleStatus
from app.domain.signals import (
    DatePrecision,
    EventDate,
    EventDateBasis,
    EvidenceCheck,
    InvalidSignalError,
    PublishedAt,
    PublishedAtSource,
    SignalProvider,
    SignalType,
)
from app.jobs.collect_company_signals import JOB_NAME
from app.models.signal_run import SignalRun
from app.schemas.company_signals import (
    CurrencyView,
    EventDateView,
    EvidenceView,
    FeedEventDate,
    LifecycleView,
    Provenance,
    ProviderCoverage,
    PublishedAtView,
    RunError,
    SignalDates,
    SignalFeedItem,
    SignalFeedResponse,
    SignalListResponse,
    SignalRunResult,
    SignalRunSummary,
    SignalView,
    SourceRef,
)
from app.services.company_signals import SignalFlags
from app.utils.domain import is_valid_domain, normalize_domain

logger = logging.getLogger(__name__)

MAX_PAGE_SIZE = 100
MAX_FEED_PAGE_SIZE = 200
_RUN_NOT_FOUND = AppError("signal_run_not_found", "Signal run not found", status_code=404)
_QUOTA_UNAVAILABLE = AppError(
    "quota_unavailable", "Request quotas cannot be checked right now.", status_code=503
)


class SignalQuotaBucket(StrEnum):
    # Prefixed so a signals window never shares a counter with people's or research's.
    RUN_CREATE = "signal_run_create"
    RUN_STATUS = "signal_run_status"
    READ = "signal_read"


def quota_limit(bucket: SignalQuotaBucket) -> QuotaLimit:
    if bucket is SignalQuotaBucket.RUN_CREATE:
        return QuotaLimit(
            bucket.value, settings.signal_quota_run_requests_per_hour, timedelta(hours=1)
        )
    if bucket is SignalQuotaBucket.RUN_STATUS:
        return QuotaLimit(
            bucket.value, settings.signal_quota_status_requests_per_minute, timedelta(minutes=1)
        )
    return QuotaLimit(
        bucket.value, settings.signal_quota_read_requests_per_minute, timedelta(minutes=1)
    )


async def enforce_quota(
    quota: CallerQuota | None, bucket: SignalQuotaBucket, caller: ServiceCaller
) -> None:
    """Per authenticated service. No backend, or no answer from it, refuses."""
    if quota is None:
        raise _QUOTA_UNAVAILABLE
    try:
        await quota.consume(quota_limit(bucket), caller.service)
    except QuotaUnavailableError:
        raise _QUOTA_UNAVAILABLE from None
    except QuotaExceededError as exc:
        logger.warning(
            "signals.quota.exceeded",
            extra={"extra_fields": {"service_caller": caller.service, "bucket": bucket.value}},
        )
        raise AppError(
            "quota_exceeded",
            "Request quota exceeded for this service.",
            status_code=429,
            details={"retry_after_seconds": exc.retry_after_seconds},
        ) from None


def run_key(caller: ServiceCaller, request_id: str) -> str:
    return f"{caller.service}/{request_id}"


def owns_run(caller: ServiceCaller, run: SignalRun) -> bool:
    return run.request_id.startswith(f"{caller.service}/")


def _domain(raw: str) -> str:
    normalized = normalize_domain(raw)
    # An IP address is not a company's domain (and would point collection
    # at an arbitrary host).
    if not is_valid_domain(normalized) or _is_ip_literal(normalized):
        raise AppError("invalid_domain", f"Not a usable domain: {raw!r}", status_code=422)
    return normalized


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    return True


async def start_signal_run(
    db: AsyncSession, *, caller: ServiceCaller, domain: str, request_id: str
) -> SignalRunResult:
    normalized = _domain(domain)
    flags = SignalFlags.from_settings(settings)
    if not flags.collection:
        raise AppError(
            "signal_collection_disabled", "Signal collection is disabled.", status_code=503
        )
    if not flags.any_provider:
        raise AppError(
            "no_signal_providers_enabled", "No signal provider is enabled.", status_code=503
        )

    run, created = await run_db.create_or_get_existing(
        db, request_id=run_key(caller, request_id), domain=normalized
    )
    await db.commit()
    if not created and run.domain != normalized:
        raise AppError(
            "request_id_conflict",
            f"request_id {request_id!r} is already associated with domain "
            f"{run.domain!r}, not {normalized!r}",
            status_code=409,
        )
    logger.info(
        "signals.accepted",
        extra={
            "extra_fields": {
                "sourcing_run_id": str(run.id),
                "domain": normalized,
                "deduplicated": not created,
            }
        },
    )
    if created:
        try:
            await get_redis_pool().enqueue_job(
                JOB_NAME, str(run.id), _job_id=f"signal-run:{run.id}"
            )
        except Exception as exc:
            logger.error(
                "signals.dispatch_failed",
                extra={"extra_fields": {"sourcing_run_id": str(run.id), **exception_fields(exc)}},
            )
            await run_db.mark_dispatch_failed(db, run_id=run.id)
            await db.commit()
            refreshed = await run_db.get_by_id(db, run_id=run.id)
            assert refreshed is not None
            run = refreshed
    return _run_result(run)


async def get_signal_run(
    db: AsyncSession, *, caller: ServiceCaller, run_id: UUID
) -> SignalRunResult:
    run = await run_db.get_by_id(db, run_id=run_id)
    if run is None or not owns_run(caller, run):
        raise _RUN_NOT_FOUND  # another service's run reads as absent
    return _run_result(run)


def _run_result(run: SignalRun) -> SignalRunResult:
    error = (
        RunError(code=run.error_code, message=run.error_message or "") if run.error_code else None
    )
    summary = SignalRunSummary.model_validate(run.summary) if run.summary else None
    return SignalRunResult(
        id=run.id,
        # The caller's own id, without the service prefix it is stored under.
        request_id=run.request_id.split("/", 1)[-1],
        domain=run.domain,
        status=run.status,  # type: ignore[arg-type]
        collection_status=run.collection_status,
        attempt=run.attempt,
        created_at=run.created_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
        error=error,
        summary=summary,
    )


async def list_company_signals(
    db: AsyncSession,
    *,
    domain: str,
    limit: int,
    cursor: str | None,
    include_invalidated: bool,
    current_only: bool,
) -> SignalListResponse:
    normalized = _domain(domain)
    if not 1 <= limit <= MAX_PAGE_SIZE:
        raise AppError("invalid_limit", f"limit must be 1..{MAX_PAGE_SIZE}", status_code=422)
    after = _decode_cursor(cursor) if cursor else None
    now = datetime.now(UTC)

    rows = await reads_db.list_signals(
        db,
        domain=normalized,
        include_invalidated=include_invalidated,
        after=after,
        limit=limit,
        # Filtered in the query, so pages over current signals stay full.
        current=currency_bounds(now=now) if current_only else None,
    )
    page, more = rows[:limit], len(rows) > limit
    evidence = await reads_db.current_evidence(
        db, signals=[(row.id, row.current_revision_id) for row in page]
    )
    views = [_signal_view(row, evidence.get(row.id, []), now) for row in page]
    if current_only:
        # The query already selected current signals; the full assessment
        # stays the authority (a stored date the contract now refuses, for
        # one, is shown as undated and dropped here).
        views = [view for view in views if view.currency.is_current]
    next_cursor = _encode_cursor(page[-1].first_observed_at, page[-1].id) if more else None
    return SignalListResponse(
        domain=normalized,
        generated_at=now,
        coverage=await _coverage(db, normalized),
        signals=views,
        limit=limit,
        next_cursor=next_cursor,
    )


async def _coverage(db: AsyncSession, domain: str) -> list[ProviderCoverage]:
    """The domain's own collections, then the feeds read for every company."""
    coverage = [
        ProviderCoverage.model_validate(row, from_attributes=True)
        for row in await reads_db.coverage(db, domain=domain)
    ]
    feed = await hn_threads_db.feed_coverage(db)
    if feed is not None:
        coverage.append(
            ProviderCoverage(
                provider=SignalProvider.HN_HIRING.value, scope="feed", **feed._asdict()
            )
        )
    return coverage


async def signal_feed(
    db: AsyncSession, *, limit: int, cursor: str | None, since: datetime | None = None
) -> SignalFeedResponse:
    """Active signals across every company, oldest first, for a consumer
    that keeps its own position (inroad-docs opportunity-feed.md 3.1):
    after `cursor`, or written at or after `since` - which lets a consumer
    re-read a window it may have missed - but not both."""
    if not 1 <= limit <= MAX_FEED_PAGE_SIZE:
        raise AppError("invalid_limit", f"limit must be 1..{MAX_FEED_PAGE_SIZE}", status_code=422)
    after = _feed_position(cursor, since)
    now = datetime.now(UTC)
    rows = await reads_db.list_feed(db, after=after, limit=limit)
    evidence = await reads_db.current_evidence(
        db, signals=[(row.id, row.current_revision_id) for row in rows]
    )
    items = [_feed_item(row, evidence.get(row.id, []), now) for row in rows]
    next_cursor = _encode_cursor(rows[-1].created_at, rows[-1].id) if rows else cursor
    return SignalFeedResponse(generated_at=now, items=items, next_cursor=next_cursor)


def _feed_position(cursor: str | None, since: datetime | None) -> tuple[datetime, UUID] | None:
    if cursor and since is not None:
        raise AppError("invalid_position", "Pass cursor or since, not both", status_code=422)
    if cursor:
        return _decode_cursor(cursor)
    if since is None:
        return None
    if since.tzinfo is None:
        raise AppError("invalid_since", "since must carry a time zone", status_code=422)
    # The nil UUID sorts first, so (since, nil) admits every row written at `since`.
    return since.astimezone(UTC), UUID(int=0)


def _feed_item(row, evidence_rows, now: datetime) -> SignalFeedItem:  # type: ignore[no-untyped-def]
    event_date = _event_date(row)
    published = _published(row)
    excerpt = next((item.excerpt for item in evidence_rows if item.excerpt), None)
    return SignalFeedItem(
        signal_id=row.id,
        domain=row.domain,
        signal_type=row.signal_type,
        provider=row.provider,
        claim_source=row.claim_source,
        title=row.title,
        url=row.normalized_url,
        excerpt=excerpt,
        event_date=FeedEventDate(
            start=event_date.start,
            precision=event_date.precision.value,
            basis=event_date.basis.value,
        )
        if event_date
        else None,
        published_at=published.value if published else None,
        is_current=_currency(row, event_date, published, now).is_current,
        created_at=row.created_at,
    )


def _published(row) -> PublishedAt | None:  # type: ignore[no-untyped-def]
    if row.published_at is None:
        return None
    return PublishedAt(row.published_at, PublishedAtSource(row.published_at_source))


def _currency(row, event_date, published, now: datetime) -> CurrencyAssessment:  # type: ignore[no-untyped-def]
    return assess_currency(
        CurrencyInput(
            signal_type=SignalType(row.signal_type),
            lifecycle_status=SignalLifecycleStatus(row.lifecycle_status),
            evidence_check=EvidenceCheck(row.evidence_check),
            event_date=event_date,
            published_at=published,
        ),
        now=now,
    )


def _signal_view(row, evidence_rows, now: datetime) -> SignalView:  # type: ignore[no-untyped-def]
    event_date = _event_date(row)
    published = _published(row)
    currency = _currency(row, event_date, published, now)
    return SignalView(
        id=row.id,
        signal_type=row.signal_type,
        claim_role=row.claim_role,
        claim_subject=row.claim_subject,
        title=row.title,
        description=row.description,
        counterparty=row.counterparty,
        provenance=Provenance(
            claim_source=row.claim_source,
            evidence_check=row.evidence_check,
            independent_verification=row.independent_verification,
            publisher_relation=row.publisher_relation,
            participant_basis=row.participant_basis,
            matched_alias=row.matched_alias,
            provider=row.provider,
            source_kind=row.source_kind,
            classifier_version=row.classifier_version,
        ),
        dates=SignalDates(
            event_date=EventDateView(
                start=event_date.start,
                precision=event_date.precision.value,
                basis=event_date.basis.value,
                evidence=event_date.evidence,
            )
            if event_date
            else None,
            published_at=PublishedAtView(value=published.value, source=published.source.value)
            if published
            else None,
            provider_seen_at=row.provider_seen_at,
            first_observed_at=row.first_observed_at,
            last_observed_at=row.last_observed_at,
        ),
        source=SourceRef(url=row.normalized_url, publisher_host=row.publisher_host),
        evidence=[
            EvidenceView(
                kind=item.kind,
                excerpt=item.excerpt,
                excerpt_purged=item.excerpt_purged_at is not None,
                matched_rule=item.matched_rule,
                observed_at=item.observed_at,
            )
            for item in evidence_rows
        ],
        lifecycle=LifecycleView(
            status=row.lifecycle_status,
            invalidation_reason=row.invalidation_reason,
            changed_at=row.lifecycle_changed_at,
        ),
        currency=CurrencyView(
            freshness=currency.freshness.value,
            is_current=currency.is_current,
            blockers=[blocker.value for blocker in currency.blockers],
            window_days=currency.window.days,
            window_start=currency.window_start,
        ),
    )


def _event_date(row) -> EventDate | None:  # type: ignore[no-untyped-def]
    if row.event_date is None:
        return None
    try:
        return EventDate(
            start=row.event_date
            if isinstance(row.event_date, date)
            else date.fromisoformat(row.event_date),
            precision=DatePrecision(row.event_date_precision),
            basis=EventDateBasis(row.event_date_basis),
            evidence=row.event_date_evidence,
        )
    except (InvalidSignalError, ValueError):
        # A stored date the contract now refuses: shown as undated (and so
        # never current) rather than guessed.
        return None


def _encode_cursor(at: datetime, signal_id: UUID) -> str:
    raw = json.dumps([at.isoformat(), str(signal_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        when, signal_id = json.loads(base64.urlsafe_b64decode(padded.encode()))
        if not isinstance(when, str) or not isinstance(signal_id, str):
            raise TypeError("cursor fields must be strings")
        parsed = datetime.fromisoformat(when)
        if parsed.tzinfo is None:
            raise ValueError("naive")
        # Normalized here so an offset at the edge of the datetime range
        # fails as a bad cursor, not later inside the database driver.
        return parsed.astimezone(UTC), UUID(signal_id)
    except (ValueError, TypeError, OverflowError, binascii.Error, json.JSONDecodeError) as exc:
        raise AppError("invalid_cursor", "Not a valid cursor", status_code=422) from exc
