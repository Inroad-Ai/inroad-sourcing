"""The investors our own portfolio lists know for a set of domains
(app/domain/investors.py, read by the portfolio intake job)."""

from __future__ import annotations

from collections.abc import Sequence

from app.db import portfolio as portfolio_db
from app.domain.investors import BY_SLUG
from app.pipelines.founder_customers.db.sessions import Sessions


class PortfolioInvestors:
    def __init__(self, sessions: Sessions) -> None:
        self._sessions = sessions

    async def listed(self, domains: Sequence[str]) -> dict[str, list[tuple[str, str]]]:
        async with self._sessions() as db:
            slugs = await portfolio_db.backers(db, domains=domains)
        return {
            domain: [
                (BY_SLUG[slug].name, BY_SLUG[slug].portfolio_url)
                for slug in found
                if slug in BY_SLUG
            ]
            for domain, found in slugs.items()
        }
