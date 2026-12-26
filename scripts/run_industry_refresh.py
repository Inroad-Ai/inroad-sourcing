"""Runs one industry refresh now, in this process, instead of waiting for
the 03:15 UTC cron. Needs INDUSTRY_EXPLORE_ENABLED=true. Usage:

    uv run python scripts/run_industry_refresh.py climate-tech
    uv run python scripts/run_industry_refresh.py climate-tech --again

--again replaces today's refresh if it was never published. A first
version is held: approve it with scripts/approve_industry_refresh.py.
Acts on DATABASE_URL."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import delete  # noqa: E402

import app.models  # noqa: E402,F401  (loads every model before the Explore ones)
from app.core.database import async_session_factory  # noqa: E402
from app.pipelines.industry_explore.db import definitions as definitions_db  # noqa: E402
from app.pipelines.industry_explore.db import refresh as refresh_db  # noqa: E402
from app.pipelines.industry_explore.jobs.refresh_industries import refresh_industry  # noqa: E402
from app.pipelines.industry_explore.models.industry_refresh import IndustryRefresh  # noqa: E402


async def main(slug: str, again: bool) -> None:
    today = datetime.now(UTC).date()
    async with async_session_factory() as db:
        if again:
            await db.execute(
                delete(IndustryRefresh).where(
                    IndustryRefresh.industry_slug == slug,
                    IndustryRefresh.run_date == today,
                    IndustryRefresh.version.is_(None),
                )
            )
            await db.commit()
        row, _ = await refresh_db.create_or_get(db, industry_slug=slug, run_date=today)
        refresh_id = row.id
        if row.version is not None:
            print(
                f"Today's {slug} build is already published (version {row.version}). "
                "A new one can run tomorrow."
            )
            return
    await refresh_industry({}, str(refresh_id))
    async with async_session_factory() as db:
        row = await refresh_db.get(db, refresh_id)
    if row is None:
        print("refresh row missing")
        return
    totals = row.totals or {}
    print(f"{row.id} {row.status} publish={row.publish_state} hold={row.hold_reason}")
    print({key: totals.get(key) for key in ("candidates", "companies", "problems")})
    for note in (row.result or {}).get("notes", []):
        print("note:", note)


async def _open_industries() -> list:
    async with async_session_factory() as db:
        return await definitions_db.open_industries(db)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    open_slugs = sorted(i.slug for i in asyncio.run(_open_industries()))
    if len(args) != 1 or args[0] not in open_slugs:
        print(__doc__)
        print("Open industries:", ", ".join(open_slugs))
        sys.exit(2)
    asyncio.run(main(args[0], "--again" in sys.argv))
