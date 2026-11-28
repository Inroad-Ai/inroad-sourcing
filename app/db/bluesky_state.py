from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bluesky_intake_state import BlueskyIntakeState


async def get_cursor(db: AsyncSession) -> int | None:
    return await db.scalar(select(func.max(BlueskyIntakeState.cursor)))


async def save_cursor(db: AsyncSession, cursor: int) -> None:
    """Keeps the one state row; the cursor only moves forward. Does not commit."""
    updated = await db.execute(
        update(BlueskyIntakeState)
        .where(BlueskyIntakeState.cursor < cursor)
        .values(cursor=cursor, updated_at=func.now())
    )
    if updated.rowcount == 0 and await get_cursor(db) is None:
        db.add(BlueskyIntakeState(cursor=cursor))
