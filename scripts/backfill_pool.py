"""One-off: add the businesses earlier customer and people searches found to the
company data. Safe to run again: a domain already held is left alone.

    PYTHONPATH=. uv run python scripts/backfill_pool.py
"""

from __future__ import annotations

import asyncio

from sqlalchemy import select

import app.models  # noqa: F401 - registers every table before the journeys' own
from app.core.database import async_session_factory
from app.pipelines.founder_customers.models.customer_search import CustomerSearch
from app.pipelines.people_search.models.people_search import PeopleSearch
from app.services import web_pool


async def main() -> None:
    sources = (("customer_search", CustomerSearch, "customers"),)
    sources += (("people_search", PeopleSearch, "companies"),)
    async with async_session_factory() as db:
        for source, model, key in sources:
            results = await db.scalars(select(model.result).where(model.result.is_not(None)))
            items = [item for result in results for item in (result or {}).get(key, [])]
            added = await web_pool.add_companies(db, source, web_pool.companies_in(items))
            await db.commit()
            print(f"{source}: {added} new companies")


if __name__ == "__main__":
    asyncio.run(main())
