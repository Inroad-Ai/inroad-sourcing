"""HTTP layer for the agents' web tools: /v1/web-search, /v1/web-pages/read and
/v1/web-findings. Research-collect scope: searches and renders are paid.
/v1/web-providers shows the shared provider pool's state (research-read scope)."""

from __future__ import annotations

import contextlib
import hashlib
import json
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.redis import get_redis_pool
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.domain.olostep import OlostepCallBudget
from app.net import web_access
from app.net.fetcher import SafeFetcher
from app.net.web_access import WebAccess
from app.schemas.web import (
    FindingsIn,
    FindingsOut,
    PageIn,
    PageOut,
    WebHit,
    WebProvidersOut,
    WebProviderStatusOut,
    WebSearchIn,
    WebSearchOut,
)
from app.services import web_pages, web_pool
from app.services.own_pages import READ_POLICY, OwnPages
from app.services.web_search import SearchPool

router = APIRouter(tags=["web"])

_caller = require_service_caller(
    ServiceScope.RESEARCH_COLLECT, lambda: settings.research_collect_callers
)
_reader = require_service_caller(ServiceScope.RESEARCH_READ, lambda: settings.research_read_callers)
# A provider's results are kept this long, and never stored: several forbid it.
_CACHE_SECONDS = 6 * 3600
_CALLS_PER_REQUEST = 2


def _web(redis: Any, calls: int) -> WebAccess | None:
    """The shared web pool for one request; None when no provider has a key."""
    return web_access.open_web(redis, OlostepCallBudget(calls))


def _redis() -> Any:
    try:
        return get_redis_pool()
    except RuntimeError:
        return None


async def _cached(redis: Any, key: str) -> str | None:
    try:
        return await redis.get(key) if redis is not None else None
    except Exception:  # noqa: BLE001 - an unreadable cache is a miss
        return None


def _first(out: WebSearchOut, count: int) -> WebSearchOut:
    return out.model_copy(update={"results": out.results[:count]})


@router.post("/v1/web-search", response_model=WebSearchOut)
async def web_search(body: WebSearchIn, caller: ServiceCaller = Depends(_caller)) -> WebSearchOut:
    redis = _redis()
    key = "sourcing:web-search:" + hashlib.sha256(body.query.encode()).hexdigest()
    if (hit := await _cached(redis, key)) is not None:
        return _first(WebSearchOut(**json.loads(hit)), body.max_results)
    # Each provider gets its own calls, as when each had its own client: the
    # pool below merges their results, so one may be asked after another.
    web = _web(redis, _CALLS_PER_REQUEST * max(len(settings.web_search_providers), 1))
    clients = [(name, web.only(name)) for name in web.search_providers] if web else []
    try:
        pool = SearchPool(clients, redis, daily_cap=settings.web_search_daily_cap)
        found = await pool.search(body.query)
    finally:
        if web is not None:
            await web.aclose()
    out = WebSearchOut(
        results=[WebHit(url=h.url, title=h.title, description=h.description) for h in found.hits],
        providers=found.used,
        unavailable=not found.used,
    )
    if found.used and redis is not None:
        # Kept whole, so a later ask for more is served too. A lost write only costs reuse.
        with contextlib.suppress(Exception):
            await redis.set(key, out.model_dump_json(), ex=_CACHE_SECONDS)
    return _first(out, body.max_results)


class _Rendered:
    def __init__(self, client: WebAccess) -> None:
        self._client = client

    async def read(self, url: str) -> str | None:
        try:
            return await self._client.scrape(url)
        except Exception:  # noqa: BLE001 - a page that will not render stays thin
            return None


@router.post("/v1/web-pages/read", response_model=PageOut)
async def read_page(
    body: PageIn,
    caller: ServiceCaller = Depends(_caller),
    db: AsyncSession = Depends(get_db),
) -> PageOut:
    own = OwnPages(SafeFetcher(READ_POLICY))
    web = _web(_redis(), _CALLS_PER_REQUEST)
    try:
        page = await web_pages.read(db, body.url, own=own, rendered=_Rendered(web) if web else None)
    finally:
        await own.aclose()
        if web:
            await web.aclose()
    return PageOut(**page.__dict__)


@router.post("/v1/web-findings", response_model=FindingsOut)
async def save_findings(
    body: FindingsIn,
    caller: ServiceCaller = Depends(_caller),
    db: AsyncSession = Depends(get_db),
) -> FindingsOut:
    saved = await web_pool.save_findings(db, [f.model_dump() for f in body.findings])
    return FindingsOut(accepted=saved.accepted, rejected=saved.rejected)


@router.get("/v1/web-providers", response_model=WebProvidersOut)
async def web_providers(caller: ServiceCaller = Depends(_reader)) -> WebProvidersOut:
    """Which providers and keys the shared pool can use now. Read only."""
    found = await web_access.provider_status(_redis())
    return WebProvidersOut(providers=[WebProviderStatusOut(**p.__dict__) for p in found])
