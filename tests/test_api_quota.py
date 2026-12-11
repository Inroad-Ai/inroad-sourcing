"""The external-API quota ledger: windows, the atomic spend against the real
test database, concurrency, and the intake runner stopping on a used-up
quota. No real network."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db import api_quota as quota_db
from app.discovery.open_sources import ALL_SOURCES
from app.domain.api_quota import QuotaRule, period_start
from app.domain.open_sources import OpenSource, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry
from app.jobs import whois_domain_age
from app.jobs.register_common import API_POLICY
from app.models.api_quota_usage import ApiQuotaUsage
from app.net.fetcher import SafeFetcher
from app.services import open_source_intake
from tests.mock_transport import StreamingMockTransport, streaming_response

TODAY = date(2026, 12, 10)  # a Thursday


def test_windows_start_where_the_platform_resets():
    assert period_start("day", TODAY) == TODAY
    assert period_start("week", TODAY) == date(2026, 12, 7)
    assert period_start("month", TODAY) == date(2026, 12, 1)
    assert period_start("total", TODAY) == period_start("total", date(2030, 1, 1))


@pytest.mark.asyncio
async def test_spend_stops_exactly_at_the_limit_and_resets_next_day(db_session):
    rule = QuotaRule(3, "day")
    spent = [
        await quota_db.try_spend(db_session, source="t", rules=(rule,), today=TODAY)
        for _ in range(5)
    ]
    assert spent == [True, True, True, False, False]
    assert await quota_db.used(db_session, source="t", rule=rule, today=TODAY) == 3
    tomorrow = date(2026, 12, 11)
    assert await quota_db.try_spend(db_session, source="t", rules=(rule,), today=tomorrow)


@pytest.mark.asyncio
async def test_a_refused_rule_counts_nothing_on_the_others(db_session):
    rules = (QuotaRule(10, "day"), QuotaRule(1, "total"))
    assert await quota_db.try_spend(db_session, source="t", rules=rules, today=TODAY)
    assert not await quota_db.try_spend(db_session, source="t", rules=rules, today=TODAY)
    assert await quota_db.used(db_session, source="t", rule=rules[0], today=TODAY) == 1


@pytest.mark.asyncio
async def test_total_never_resets(db_session):
    rule = QuotaRule(1, "total")
    assert await quota_db.try_spend(db_session, source="t", rules=(rule,), today=TODAY)
    assert not await quota_db.try_spend(
        db_session, source="t", rules=(rule,), today=date(2027, 6, 1)
    )


@pytest.mark.asyncio
async def test_parallel_workers_never_go_over_the_limit(test_database_url):
    source = f"race-{uuid.uuid4().hex[:8]}"
    rule = QuotaRule(5, "day")
    engine = create_async_engine(test_database_url, pool_size=10)
    try:

        async def one() -> bool:
            async with AsyncSession(engine) as db:
                return await quota_db.try_spend(db, source=source, rules=(rule,), today=TODAY)

        results = await asyncio.gather(*(one() for _ in range(20)))
        assert sum(results) == 5
        async with AsyncSession(engine) as db:
            assert await quota_db.used(db, source=source, rule=rule, today=TODAY) == 5
            await db.execute(delete(ApiQuotaUsage).where(ApiQuotaUsage.source == source))
            await db.commit()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_the_runner_makes_no_request_once_the_quota_is_used_up():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return streaming_response(200, content=b"1")

    spec = OpenSource(
        source="t",
        host="api.example.com",
        licence="test",
        pages=lambda today: [Page(url=f"https://api.example.com/{i}") for i in range(5)],
        parse=lambda body, today: ParsedPage(
            [RegisterEntry(source="t", external_id=uuid.uuid4().hex, company_name="X", country="")],
            1,
        ),
        quotas=(QuotaRule(2, "day"),),
    )
    allowance = iter([True, True, False, False, False])

    async def spend() -> bool:
        return next(allowance)

    async def store(entries):
        return len(entries)

    async def no_sleep(_):
        return None

    fetcher = SafeFetcher(API_POLICY, transport=StreamingMockTransport(handler))
    outcome = await open_source_intake.run(
        spec, fetcher=fetcher, policy=API_POLICY, store=store, sleep=no_sleep, spend=spend
    )
    await fetcher.aclose()
    assert len(seen) == 2
    assert (outcome.requests, outcome.failed, outcome.quota_exhausted) == (2, 0, True)


def test_limited_sources_carry_their_published_limits():
    by_name = {s.source: s for s in ALL_SOURCES}
    assert by_name["fda_510k"].quotas == (QuotaRule(900, "day"),)
    assert by_name["france_sirene"].min_interval_seconds >= 2.0  # 30 a minute
    assert by_name["itunes_apps"].min_interval_seconds >= 3.0  # ~20 a minute
    assert by_name["nih_reporter"].min_interval_seconds >= 1.0  # 1 a second
    assert (QuotaRule(480, "total"),) == whois_domain_age.QUOTAS
    for spec in ALL_SOURCES:
        assert all(rule.limit > 0 for rule in spec.quotas)


@pytest.mark.asyncio
async def test_enrichment_helpers_pick_untried_leads_and_merge_facts(db_session):
    from app.db import register_discoveries as register_db
    from app.domain.register_discovery import RegisterSource

    await register_db.insert_batch(
        db_session,
        [
            RegisterEntry(
                source=RegisterSource.YC,
                external_id="acme",
                company_name="Acme",
                country="US",
                domain="acme.com",
            ),
        ],
    )
    leads = await register_db.leads_missing(
        db_session, marker="yc_checked_on", source=RegisterSource.YC, limit=5
    )
    assert [slug for _, slug, _ in leads] == ["acme"]
    await register_db.merge_raw_data(db_session, leads[0][0], {"yc_checked_on": "2026-12-10"})
    assert (
        await register_db.leads_missing(
            db_session, marker="yc_checked_on", source=RegisterSource.YC, limit=5
        )
        == []
    )
