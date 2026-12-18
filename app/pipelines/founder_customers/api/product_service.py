"""Caller-facing product reads: the same quota as a customer search,
idempotent creation and dispatch, and reading a caller's own read. The work
is the read_product job (jobs/read_product.py)."""

from __future__ import annotations

import logging
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.redis import get_redis_pool
from app.core.service_auth import ServiceCaller
from app.core.settings import settings
from app.models import ProductRead
from app.pipelines.founder_customers.core.policy import PRODUCT_READ_JOB_NAME, product_read_job_id
from app.pipelines.founder_customers.db import product_read as read_db
from app.pipelines.founder_customers.schemas.product_read import (
    ProductReadRequest,
    ProductReadResult,
    ProductSuggestion,
    ReadPage,
)
from app.schemas.research_run import ResearchRunError, ResearchRunStatus

logger = logging.getLogger(__name__)

_NOT_FOUND = AppError("product_read_not_found", "Product read not found", status_code=404)
_DISABLED = AppError("product_read_disabled", "Reading a website is turned off.", status_code=503)


async def start_read(
    db: AsyncSession, *, caller: ServiceCaller, body: ProductReadRequest
) -> ProductReadResult:
    if not settings.customer_search_enabled:
        raise _DISABLED
    read, created = await read_db.create_or_get_existing(
        db, caller_service=caller.service, request_id=body.request_id, website=body.website
    )
    if created:
        try:
            await get_redis_pool().enqueue_job(
                PRODUCT_READ_JOB_NAME,
                str(read.id),
                _job_id=product_read_job_id(read.id, read.attempt),
            )
        except Exception:
            logger.exception(
                "product_read.dispatch_failed", extra={"extra_fields": {"read": str(read.id)}}
            )
            await read_db.mark_dispatch_failed(db, read_id=read.id)
            refreshed = await read_db.get_for_caller(
                db, caller_service=caller.service, read_id=read.id
            )
            assert refreshed is not None
            read = refreshed
    return to_result(read)


async def get_read(db: AsyncSession, *, caller: ServiceCaller, read_id: UUID) -> ProductReadResult:
    read = await read_db.get_for_caller(db, caller_service=caller.service, read_id=read_id)
    if read is None:
        raise _NOT_FOUND
    return to_result(read)


def to_result(read: ProductRead) -> ProductReadResult:
    result = read.result or {}
    product = result.get("product")
    return ProductReadResult(
        id=read.id,
        request_id=read.request_id,
        website=read.website,
        status=ResearchRunStatus(read.status),
        created_at=read.created_at,
        started_at=read.started_at,
        completed_at=read.completed_at,
        error=(
            ResearchRunError(code=read.error_code, message=read.error_message or "")
            if read.error_code
            else None
        ),
        product=ProductSuggestion.model_validate(product) if product else None,
        pages=[ReadPage.model_validate(p) for p in result.get("pages", [])],
        notes=result.get("notes", []),
        usage=result.get("usage"),
    )
