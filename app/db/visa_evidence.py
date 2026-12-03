from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.company_signal import CompanySignal
from app.models.signal_evidence import SignalEvidence
from app.models.signal_source_item import SignalSourceItem

HN_PROVIDER = "hn_hiring"
_MAX_POSTS = 5


async def hn_hiring_headers(db: AsyncSession, *, domain: str) -> list[tuple[str, str]]:
    """(header, post url) for the domain's active Hacker News hiring posts,
    newest first: the header line is where posts mark VISA."""
    rows = await db.execute(
        select(SignalEvidence.excerpt, SignalSourceItem.normalized_url)
        .join(CompanySignal, CompanySignal.id == SignalEvidence.signal_id)
        .join(SignalSourceItem, SignalSourceItem.id == CompanySignal.source_item_id)
        .where(
            CompanySignal.domain == domain,
            CompanySignal.lifecycle_status == "active",
            SignalSourceItem.provider == HN_PROVIDER,
            SignalEvidence.excerpt.is_not(None),
        )
        .order_by(CompanySignal.last_observed_at.desc())
        .limit(_MAX_POSTS)
    )
    return [(excerpt, url) for excerpt, url in rows.all() if excerpt]
