"""Seeds an industry a person asked for, once: Olostep searches and
Wikidata's industry field give the first companies, stored as leads like any
source's. Then today's refresh is started, which reads, sorts and publishes
them. No model here; one source failing costs only its leads."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from arq.jobs import Job

from app.core.logging import exception_fields
from app.core.settings import settings
from app.domain.budget import JobBoardBudget
from app.domain.olostep import OlostepCallBudget, OlostepError, SearchHit
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.jobs.register_common import API_POLICY, store_entries
from app.net.fetcher import SafeFetcher
from app.net.olostep import OlostepClient
from app.pipelines.industry_explore.core import progress
from app.pipelines.industry_explore.core.industry_list import Industry
from app.pipelines.industry_explore.core.policy import IndustryRefreshPolicy
from app.pipelines.industry_explore.db import companies as companies_db
from app.pipelines.industry_explore.db import definitions as definitions_db
from app.pipelines.industry_explore.db import news_hits as news_db
from app.pipelines.industry_explore.jobs.refresh_industries import _sessions, start_one
from app.pipelines.industry_explore.steps.seed import news, rules

logger = logging.getLogger(__name__)

JOB_NAME = "seed_industry"
SEED_SOURCES = {
    "olostep": RegisterSource.OLOSTEP_INDUSTRY,
    "wikidata": RegisterSource.WIKIDATA_INDUSTRY,
}
SEED_TIMEOUT_SECONDS = 600


Report = Callable[..., Awaitable[None]]


async def _quiet(**_: int) -> None:
    return None


async def olostep_leads(
    industry: Industry, policy: IndustryRefreshPolicy, report: Report = _quiet
) -> list[RegisterEntry]:
    key = settings.olostep_api_key.get_secret_value()
    if not key:
        return []
    queries = rules.search_queries(industry, limit=policy.seed_max_searches)
    client = OlostepClient(
        api_key=key,
        base_url=settings.olostep_base_url,
        budget=OlostepCallBudget(len(queries)),
        timeout_seconds=settings.olostep_timeout_seconds,
    )
    results: list[tuple[str, list[SearchHit]]] = []
    try:
        for done, query in enumerate(queries):
            await report(
                searches_done=done,
                searches_total=len(queries),
                found_search=len(rules.leads_from_hits(industry, results)),
            )
            try:
                results.append((query, await client.search(query)))
            except OlostepError as exc:
                logger.warning(
                    "industry_seed.search_failed",
                    extra={"extra_fields": {"industry": industry.slug, **exception_fields(exc)}},
                )
    finally:
        await client.aclose()
    return rules.leads_from_hits(industry, results)


async def news_hits(industry: Industry, report: Report = _quiet) -> list[news.NewsHit]:
    """Public news about the industry's funding, launches and hiring, once."""
    key = settings.olostep_api_key.get_secret_value()
    if not key:
        return []
    today = datetime.now(UTC).date()
    queries = news.news_queries(industry, today)
    client = OlostepClient(
        api_key=key,
        base_url=settings.olostep_base_url,
        budget=OlostepCallBudget(len(queries)),
        timeout_seconds=settings.olostep_timeout_seconds,
    )
    found: dict[str, news.NewsHit] = {}
    try:
        for done, (kind, query) in enumerate(queries):
            await report(news_done=done, news_total=len(queries), news_found=len(found))
            try:
                hits = await client.search(query)
            except OlostepError as exc:
                logger.warning(
                    "industry_seed.news_search_failed",
                    extra={"extra_fields": {"industry": industry.slug, **exception_fields(exc)}},
                )
                continue
            for hit in hits:
                item = news.hit_from(kind, query, hit, today)
                if item is not None:
                    found.setdefault(item.url, item)
    finally:
        await client.aclose()
    return list(found.values())


async def wikidata_leads(industry: Industry, policy: IndustryRefreshPolicy) -> list[RegisterEntry]:
    words = rules.industry_words(industry)
    if not words:
        return []
    fetcher = SafeFetcher(API_POLICY)
    try:
        response = await fetcher.fetch(
            rules.wikidata_url(words, limit=policy.seed_wikidata_limit, country=industry.location),
            budget=JobBoardBudget(API_POLICY),
            allowed_hosts=frozenset({rules.QLEVER_HOST}),
        )
        if not response.is_success:
            return []
        return rules.leads_from_wikidata(industry, response.body)
    except Exception as exc:  # noqa: BLE001 - one source never stops the seed
        logger.warning(
            "industry_seed.wikidata_failed",
            extra={"extra_fields": {"industry": industry.slug, **exception_fields(exc)}},
        )
        return []
    finally:
        await fetcher.aclose()


async def seed(
    industry: Industry, policy: IndustryRefreshPolicy | None = None, redis: Any = None
) -> dict[str, int]:
    policy = policy or IndustryRefreshPolicy()
    async with _sessions() as db:
        done = await companies_db.seeded_sources(
            db, slug=industry.slug, sources=[s.value for s in SEED_SOURCES.values()]
        )
    found: dict[str, list[RegisterEntry]] = {}
    counts: dict[str, int] = {}

    async def tell(**now: int) -> None:
        counts.update(now)
        if redis is not None:
            await progress.write(
                redis, industry.slug, progress.IndustryProgress(step="search", **counts)
            )

    for name, source in SEED_SOURCES.items():
        if source.value in done:
            continue  # seeded once already: never paid for twice
        if name == "olostep":
            found[name] = await olostep_leads(industry, policy, tell)
            await tell(searches_done=counts.get("searches_total", 0),
                         found_search=len(found[name]))  # fmt: skip
        else:
            await tell()
            found[name] = await wikidata_leads(industry, policy)
            await tell(found_wikidata=len(found[name]))
    async with _sessions() as db:
        has_news = await news_db.count(db, slug=industry.slug) > 0
    stored_news = 0
    if not has_news:
        items = await news_hits(industry, tell)
        async with _sessions() as db:
            stored_news = await news_db.store(db, slug=industry.slug, hits=items)
        await tell(news_found=stored_news)
    report: dict[str, int] = {"news_stored": stored_news}
    for name, entries in found.items():
        report[f"{name}_found"] = len(entries)
        report[f"{name}_stored"] = await store_entries(entries) if entries else 0
    logger.info("industry_seed.done", extra={"extra_fields": {"industry": industry.slug, **report}})
    return report


async def seed_industry(ctx: dict[str, Any], slug: str) -> dict[str, int]:
    async with _sessions() as db:
        industry = await definitions_db.resolve(db, slug)
    if industry is None:
        return {}
    try:
        return await seed(industry, redis=ctx.get("redis"))
    finally:
        await start_one(ctx["redis"], slug)


async def start_seed(redis: Any, slug: str) -> None:
    """Queues the one seed of a new industry; its refresh follows. With the
    queue down, the refresh is started on its own so the industry still builds."""
    try:
        job = await redis.enqueue_job(JOB_NAME, slug, _job_id=f"{JOB_NAME}:{slug}")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "industry_seed.enqueue_failed",
            extra={"extra_fields": {"industry": slug, **exception_fields(exc)}},
        )
        await start_one(redis, slug)
        return
    if job is None:
        # Its id is taken: queued now (the seed starts the build itself) or done before.
        async with _sessions() as db:
            done = await companies_db.seeded_sources(
                db, slug=slug, sources=[s.value for s in SEED_SOURCES.values()]
            )
        if done:
            await start_one(redis, slug)
        elif await _failed_before(redis, slug):
            # A failed seed keeps its id until arq drops the result; without a
            # new id the industry would wait on a seed that never comes.
            await redis.enqueue_job(JOB_NAME, slug, _job_id=f"{JOB_NAME}:{slug}:{int(time.time())}")
            logger.warning("industry_seed.requeued", extra={"extra_fields": {"industry": slug}})


async def _failed_before(redis: Any, slug: str) -> bool:
    """Whether the seed under the usual id already ran and failed."""
    try:
        info = await Job(
            f"{JOB_NAME}:{slug}", redis, _queue_name=redis.default_queue_name
        ).result_info()
    except Exception:  # noqa: BLE001 - unknown means leave it as it is
        return False
    return info is not None and not info.success
