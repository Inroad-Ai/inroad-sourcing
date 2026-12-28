"""Publishes a held industry refresh after a person has read it. A refresh
is held in two cases only. Its first version has fewer than 5 companies (it
publishes by itself once a refresh has 5). Or a total of at least 10 fell
below half of the last published one (it publishes by itself if the fall is
still there on the third refresh in a row). Usage:

    uv run python scripts/approve_industry_refresh.py <refresh_id>
    uv run python scripts/approve_industry_refresh.py --list

Acts on DATABASE_URL."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

import app.models  # noqa: E402,F401  (loads every model before the Explore ones)
from app.core.database import async_session_factory  # noqa: E402
from app.pipelines.industry_explore.db import refresh as refresh_db  # noqa: E402
from app.pipelines.industry_explore.models.industry_refresh import IndustryRefresh  # noqa: E402


async def _list() -> None:
    async with async_session_factory() as db:
        rows = await db.scalars(
            select(IndustryRefresh)
            .where(IndustryRefresh.publish_state == "held")
            .order_by(IndustryRefresh.run_date.desc())
            .limit(50)
        )
        for row in rows:
            print(
                row.id,
                row.industry_slug,
                row.run_date,
                row.hold_reason,
                row.totals
                and {k: row.totals.get(k) for k in ("companies", "funding_rounds_12m", "problems")},
            )


async def _approve(refresh_id: UUID) -> int:
    async with async_session_factory() as db:
        version = await refresh_db.approve(db, refresh_id=refresh_id)
    if version is None:
        print("Nothing to approve: not found, not completed, or not held.")
        return 1
    print(f"Published as version {version}.")
    return 0


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    if sys.argv[1] == "--list":
        asyncio.run(_list())
        return 0
    return asyncio.run(_approve(UUID(sys.argv[1])))


if __name__ == "__main__":
    raise SystemExit(main())
