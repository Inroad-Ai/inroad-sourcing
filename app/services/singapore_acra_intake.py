"""Monthly Singapore ACRA intake: pages through the data.gov.sg entity
search for a few tech words and stores the registered entities as leads."""

from __future__ import annotations

import asyncio
import logging

from app.discovery import singapore_acra
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import REQUEST_DELAY_SECONDS, IntakeOutcome, Sleep, Store

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_PAGES_PER_QUERY = 5


def to_entry(entity: singapore_acra.AcraEntity, query: str) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.SINGAPORE_ACRA,
        external_id=entity.uen,
        company_name=entity.entity_name,
        country="SG",
        region=None,
        industry_hint=query,
        raw_data={"entity_type": entity.entity_type},
    )


async def run(
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    store: Store,
    sleep: Sleep = asyncio.sleep,
) -> IntakeOutcome:
    budget = JobBoardBudget(policy)
    found: dict[str, RegisterEntry] = {}
    requests = failed = 0
    for query in singapore_acra.TECH_QUERIES:
        for page in range(MAX_PAGES_PER_QUERY):
            if requests:
                await sleep(REQUEST_DELAY_SECONDS)
            requests += 1
            try:
                response = await fetcher.fetch(
                    singapore_acra.build_search_url(query, PAGE_SIZE, page * PAGE_SIZE),
                    budget=budget,
                    allowed_hosts=frozenset({singapore_acra.DATA_GOV_SG_HOST}),
                    accept_content_types=("application/json",),
                )
                entities = singapore_acra.parse_entities(response.body)
            except (FetchError, singapore_acra.AcraParseError) as exc:
                failed += 1
                logger.warning(
                    "singapore_acra_intake.query_failed",
                    extra={"extra_fields": {"kind": type(exc).__name__}},
                )
                break
            for entity in entities:
                if singapore_acra.is_active(entity):
                    found.setdefault(entity.uen, to_entry(entity, query))
            if len(entities) < PAGE_SIZE:
                break
    stored = await store(list(found.values())) if found else 0
    return IntakeOutcome(requests=requests, failed=failed, found=len(found), stored=stored)
