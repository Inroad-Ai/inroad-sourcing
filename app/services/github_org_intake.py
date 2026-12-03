"""Weekly GitHub intake: searches repositories by tech and hiring keywords
and keeps each organisation once, when its repo names a homepage that could
be a company site. The caller's fetcher carries the Bearer token."""

from __future__ import annotations

import asyncio
import logging

from app.discovery import github_orgs
from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.domain.register_discovery import RegisterEntry, RegisterSource
from app.net.fetcher import FetchError, SafeFetcher
from app.services.register_intake import IntakeOutcome, Sleep, Store

logger = logging.getLogger(__name__)

PAGES_PER_QUERY = 2
# GitHub allows 30 authenticated search requests a minute.
REQUEST_DELAY_SECONDS = 2.0


def to_entry(org: github_orgs.GithubOrg, host: str) -> RegisterEntry:
    return RegisterEntry(
        source=RegisterSource.GITHUB_ORG,
        external_id=org.org_login,
        company_name=org.org_name or org.org_login,
        country="unknown",
        region=None,
        industry_hint=org.language,
        raw_data={
            "login": org.org_login,
            "stars": org.stars,
            "language": org.language,
            "domain": host,
        },
    )


async def run(
    *,
    fetcher: SafeFetcher,
    policy: JobBoardPolicy,
    store: Store,
    sleep: Sleep = asyncio.sleep,
) -> IntakeOutcome:
    budget = JobBoardBudget(policy)
    found: dict[str, RegisterEntry] = {}
    requests = failed = 0
    for query in github_orgs.SEARCH_QUERIES:
        for page in range(1, PAGES_PER_QUERY + 1):
            if requests:
                await sleep(REQUEST_DELAY_SECONDS)
            requests += 1
            try:
                response = await fetcher.fetch(
                    github_orgs.build_org_search_url(query, page),
                    budget=budget,
                    allowed_hosts=frozenset({github_orgs.GITHUB_API_HOST}),
                    accept_content_types=("application/json",),
                )
                repos = (
                    github_orgs.parse_repo_search(response.body) if response.is_success else None
                )
            except (FetchError, github_orgs.GithubParseError) as exc:
                repos = None
                logger.warning(
                    "github_org_intake.query_failed",
                    extra={"extra_fields": {"kind": type(exc).__name__}},
                )
            if repos is None:
                failed += 1
                break
            for org in repos:
                host = github_orgs.extract_homepage(org)
                if host:
                    found.setdefault(org.org_login, to_entry(org, host))
    stored = await store(list(found.values())) if found else 0
    return IntakeOutcome(requests=requests, failed=failed, found=len(found), stored=stored)
