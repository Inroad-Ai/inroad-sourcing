"""Reads the earlier search a repeat search may reuse (core/reuse.py), once
per search. Any doubt (nothing found, an unreadable plan, a database error)
means no reuse, and the stages run as they would for a new product."""

from __future__ import annotations

import logging
from datetime import timedelta
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from app.core.logging import exception_fields
from app.pipelines.founder_customers.core.policy import CustomerSearchPolicy
from app.pipelines.founder_customers.core.reuse import (
    REUSED_FROM,
    EarlierSearch,
    earlier_search,
    same_product,
)
from app.pipelines.founder_customers.db import customer_search as search_db
from app.pipelines.founder_customers.db.sessions import Sessions
from app.pipelines.founder_customers.schemas.customer_search import CustomerSearchBrief

logger = logging.getLogger(__name__)


class EarlierSearches:
    def __init__(self, sessions: Sessions, search_id: UUID, policy: CustomerSearchPolicy) -> None:
        self._sessions = sessions
        self._search_id = search_id
        self._policy = policy
        self._found: EarlierSearch | None = None
        self._looked = False

    async def find(self, brief: CustomerSearchBrief) -> EarlierSearch | None:
        if not self._looked:
            self._looked = True
            self._found = await self._read(brief)
        return self._found

    async def _read(self, brief: CustomerSearchBrief) -> EarlierSearch | None:
        try:
            async with self._sessions() as db:
                run = await search_db.latest_same_product(
                    db,
                    search_id=self._search_id,
                    same=same_product(brief),
                    max_age=timedelta(days=self._policy.reuse_plan_days),
                    reused_flag=REUSED_FROM,
                )
        except SQLAlchemyError as exc:
            logger.warning(
                "customer_search.reuse_lookup_failed",
                extra={"extra_fields": exception_fields(exc)},
            )
            return None
        if run is None:
            return None
        found = earlier_search(str(run.search_id), run.plan, run.competitors, brief, self._policy)
        if found is None:
            logger.info("customer_search.reuse_refused")
        return found
