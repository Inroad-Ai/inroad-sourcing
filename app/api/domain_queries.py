"""HTTP layer for /v1/domain-queries: the ready-made Discover queries.
Static catalog, signals read scope. Sourcing never runs a query."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.core.errors import AppError
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.discovery import domain_query_catalog as catalog
from app.domain.domain_query import DomainQuery, QueryCategory
from app.schemas.domain_query import DomainQueryResponse

router = APIRouter(prefix="/v1/domain-queries", tags=["domain-queries"])

_read_caller = require_service_caller(
    ServiceScope.SIGNALS_READ, lambda: settings.signal_read_callers
)


def _to_response(query: DomainQuery) -> DomainQueryResponse:
    return DomainQueryResponse(
        slug=query.slug,
        label=query.label,
        category=query.category.value,
        filters=dict(query.filters),
    )


@router.get("", response_model=list[DomainQueryResponse])
async def list_domain_queries(
    category: QueryCategory | None = Query(default=None),
    caller: ServiceCaller = Depends(_read_caller),
) -> list[DomainQueryResponse]:
    return [_to_response(q) for q in catalog.get_catalog() if category in (None, q.category)]


@router.get("/{slug}", response_model=DomainQueryResponse)
async def get_domain_query(
    slug: str, caller: ServiceCaller = Depends(_read_caller)
) -> DomainQueryResponse:
    query = catalog.get_by_slug(slug)
    if query is None:
        raise AppError("domain_query_not_found", "no such query", status_code=404)
    return _to_response(query)
