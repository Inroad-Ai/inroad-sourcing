"""HTTP layer for /v1/product-reads: read a founder's own website. Same
authentication, caller allow-lists and quota as /v1/customer-searches."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.service_auth import ServiceCaller
from app.pipelines.founder_customers.api import product_service
from app.pipelines.founder_customers.api.routes import _read_caller, collect_access
from app.pipelines.founder_customers.schemas.product_read import (
    ProductReadRequest,
    ProductReadResult,
)

router = APIRouter(prefix="/v1/product-reads", tags=["product-reads"])


@router.post(
    "",
    response_model=ProductReadResult,
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ProductReadRequest.model_json_schema()}},
        }
    },
)
async def create_product_read(
    request: Request,
    caller: ServiceCaller = Depends(collect_access),
    db: AsyncSession = Depends(get_db),
) -> ProductReadResult:
    """Starts a read (idempotent per request_id) and returns at once; poll GET /{id}."""
    try:
        body = ProductReadRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False, include_context=False)
        raise RequestValidationError(errors) from None
    return await product_service.start_read(db, caller=caller, body=body)


@router.get("/{read_id}", response_model=ProductReadResult)
async def get_product_read(
    read_id: UUID,
    caller: ServiceCaller = Depends(_read_caller),
    db: AsyncSession = Depends(get_db),
) -> ProductReadResult:
    return await product_service.get_read(db, caller=caller, read_id=read_id)
