"""HTTP layer for the agents' web tools: /v1/web-search, /v1/web-pages/read and
/v1/web-findings. Research-collect scope: searches and renders are paid."""

from __future__ import annotations

import contextlib
import hashlib
import json
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.olostep_gate import olostep_gate
from app.core.redis import get_redis_pool
from app.core.service_auth import ServiceCaller, ServiceScope, require_service_caller
from app.core.settings import settings
from app.domain.olostep import OlostepCallBudget
from app.net.fetcher import SafeFetcher
from app.net.olostep import OlostepClient
from app.schemas.web import (
    FindingsIn,
    FindingsOut,
    PageIn,
    PageOut,
    WebHit,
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
# A provider's results are kept this long, and never stored: several forbid it.
_CACHE_SECONDS = 6 * 3600
_CALLS_PER_REQUEST = 2


def _olostep(redis: Any) -> OlostepClient | None:
    key = settings.olostep_api_key.get_secret_value()
    if not key:
        return None
    return OlostepClient(
        api_key=key,
        base_url=settings.olostep_base_url,
        budget=OlostepCallBudget(_CALLS_PER_REQUEST),
        timeout_seconds=settings.olostep_timeout_seconds,
        gate=olostep_gate(redis),
    )


# Name to client factory. A factory answering None has no key and is skipped.
PROVIDERS = {"olostep": _olostep}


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
    clients = [
        (name, client)
        for name in settings.web_search_providers
        if name in PROVIDERS and (client := PROVIDERS[name](redis)) is not None
    ]
    try:
        pool = SearchPool(clients, redis, daily_cap=settings.web_search_daily_cap)
        found = await pool.search(body.query)
    finally:
        for _, client in clients:
            await client.aclose()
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
    def __init__(self, client: OlostepClient) -> None:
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
    olostep = _olostep(_redis())
    try:
        page = await web_pages.read(
            db, body.url, own=own, rendered=_Rendered(olostep) if olostep else None
        )
    finally:
        await own.aclose()
        if olostep:
            await olostep.aclose()
    return PageOut(**page.__dict__)


@router.post("/v1/web-findings", response_model=FindingsOut)
async def save_findings(
    body: FindingsIn,
    caller: ServiceCaller = Depends(_caller),
    db: AsyncSession = Depends(get_db),
) -> FindingsOut:
    saved = await web_pool.save_findings(db, [f.model_dump() for f in body.findings])
    return FindingsOut(accepted=saved.accepted, rejected=saved.rejected)
