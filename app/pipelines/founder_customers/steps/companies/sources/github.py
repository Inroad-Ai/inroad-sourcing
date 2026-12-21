"""GitHub repository search as a source: organisations whose recent public
repositories are about the technologies the customer uses, each with the
homepage its repository names. GitHub's official search API, through
SafeFetcher pinned to api.github.com; the token, when set, only raises the
rate limits (30 searches a minute instead of 10)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from app.discovery import github_orgs
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.net.fetcher import SafeFetcher
from app.pipelines.founder_customers.core.searches import GITHUB as GITHUB_SEARCH
from app.pipelines.founder_customers.shared.text import quote_of
from app.pipelines.founder_customers.steps.companies.leads import GITHUB, TECH, Lead, LeadProof
from app.pipelines.founder_customers.steps.companies.sources.base import LeadContext

logger = logging.getLogger(__name__)

# Repositories with some use but not the giant projects of the tools
# themselves (kubernetes/kubernetes is not a customer).
STARS = "10..5000"
TERMS_PER_SEARCH = 2


def search_url(terms: list[str], *, since: datetime) -> str:
    query = " ".join(terms[:TERMS_PER_SEARCH])
    query += f" stars:{STARS} pushed:>{since.date().isoformat()}"
    params = {"q": query, "sort": "updated", "order": "desc", "per_page": 50}
    return f"{github_orgs.SEARCH_URL}?{urlencode(params)}"


class GithubLeads:
    name = GITHUB

    def __init__(self, fetcher: SafeFetcher | None, policy: JobBoardPolicy) -> None:
        self._fetcher = fetcher
        self._policy = policy
        self.failed = False
        self.searches = 0

    async def find(self, context: LeadContext) -> list[Lead]:
        if self._fetcher is None or not context.plan.is_on(GITHUB_SEARCH):
            return []
        since = datetime.now(UTC) - timedelta(days=context.policy.github_active_days)
        budget = JobBoardBudget(self._policy)
        leads: list[Lead] = []
        searched = [t for t in context.types if t.plan.tech_terms]
        for company_type in searched[: context.policy.max_github_searches]:
            terms = company_type.plan.tech_terms
            try:
                self.searches += 1
                response = await self._fetcher.fetch(
                    search_url(terms, since=since),
                    budget=budget,
                    allowed_hosts=frozenset({github_orgs.GITHUB_API_HOST}),
                    accept_content_types=("application/json",),
                )
                repos = github_orgs.parse_repo_search(response.body) if response.is_success else []
                if not response.is_success:
                    self.failed = True
            except Exception as exc:  # noqa: BLE001 - a refused or broken search is one failure
                self.failed = True
                logger.warning(
                    "customer_search.github_failed",
                    extra={"extra_fields": {"error": type(exc).__name__}},
                )
                continue
            match = " ".join(terms[:TERMS_PER_SEARCH])
            for repo in repos:
                host = github_orgs.extract_homepage(repo)
                if not host:
                    continue
                url = f"https://github.com/{repo.org_login}/{repo.repo_name}"
                quote = quote_of(repo.description or repo.repo_name, context.policy.max_quote_chars)
                leads.append(
                    Lead(
                        GITHUB,
                        company_type.id,
                        repo.org_login,
                        host,
                        match,
                        TECH,
                        LeadProof(quote=quote, url=url),
                    )
                )
        return leads

    def usage(self) -> dict[str, int]:
        return {"github_searches": self.searches}
