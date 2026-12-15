"""The external-API quota ledger (app/domain/api_quota.py)."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.api_quota import QuotaRule, period_start
from app.models.api_quota_usage import ApiQuotaUsage


async def try_spend(
    db: AsyncSession, *, source: str, rules: tuple[QuotaRule, ...], today: date, amount: int = 1
) -> bool:
    """Counts `amount` requests against every rule unless one would go over
    its limit; then nothing is counted. Each rule is one atomic upsert
    guarded by `used + amount <= limit`, so concurrent workers cannot both
    take the last unit. Commits on success, rolls back on refusal."""
    for rule in rules:
        if rule.limit < amount:
            await db.rollback()
            return False
        statement = (
            pg_insert(ApiQuotaUsage)
            .values(
                source=source,
                period=rule.period,
                period_start=period_start(rule.period, today),
                used=amount,
            )
            .on_conflict_do_update(
                index_elements=[
                    ApiQuotaUsage.source,
                    ApiQuotaUsage.period,
                    ApiQuotaUsage.period_start,
                ],
                set_={"used": ApiQuotaUsage.used + amount},
                where=ApiQuotaUsage.used + amount <= rule.limit,
            )
            .returning(ApiQuotaUsage.used)
        )
        if (await db.execute(statement)).scalar_one_or_none() is None:
            await db.rollback()
            return False
    await db.commit()
    return True


async def used(db: AsyncSession, *, source: str, rule: QuotaRule, today: date) -> int:
    value = await db.scalar(
        select(ApiQuotaUsage.used).where(
            ApiQuotaUsage.source == source,
            ApiQuotaUsage.period == rule.period,
            ApiQuotaUsage.period_start == period_start(rule.period, today),
        )
    )
    return value or 0
