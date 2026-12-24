"""GitHub developers, when the plan asks for developers. GitHub's official
users search through SafeFetcher pinned to api.github.com, then each user's
public profile. Free: no Olostep credits. On 403 or 429 GitHub is stopped
for this search with a note; the other sources go on."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from app.domain.budget import JobBoardBudget
from app.domain.job_board import JobBoardPolicy
from app.net.fetcher import FetchedResponse, SafeFetcher
from app.pipelines.people_search.core.policy import PeopleSearchPolicy
from app.pipelines.people_search.core.state import SearchState
from app.pipelines.people_search.steps.github import rules

logger = logging.getLogger(__name__)

RATE_LIMITED_NOTE = "GitHub asked us to slow down, so fewer developers were searched."
FAILED_NOTE = "GitHub did not answer this time, so fewer developers were searched."


@dataclass(frozen=True)
class GithubFetchPolicy(JobBoardPolicy):
    # Retries are this stage's: one more try on a 5xx.
    max_retries: int = 0
    connect_timeout_seconds: float = 10.0
    read_timeout_seconds: float = 10.0
    overall_timeout_seconds: float = 60.0
    max_total_requests: int = 24
    max_response_bytes: int = 2 * 1024 * 1024


FETCH_POLICY = GithubFetchPolicy()


class _Stopped(Exception):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


class GithubStage:
    name = "github"

    def __init__(
        self,
        fetcher: SafeFetcher | None,
        policy: PeopleSearchPolicy,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._fetcher = fetcher
        self._policy = policy
        self._clock = clock
        self.searches = 0
        self.profiles = 0
        self.repo_reads = 0

    async def run(self, state: SearchState) -> None:
        if self._fetcher is None or state.plan is None or "developer" not in state.plan.kinds:
            return
        budget = JobBoardBudget(FETCH_POLICY)
        terms = rules.search_terms(state.plan, state.brief.who, self._policy.max_github_searches)
        try:
            found: list[str] = []
            for term in terms:
                if await state.should_stop():
                    break
                response = await self._get(rules.search_url(term, state.place), budget)
                self.searches += 1
                if response is not None:
                    found += [x for x in rules.logins(response.body) if x not in found]
            for login in found[: self._policy.max_github_profiles]:
                if await state.should_stop():
                    break
                url = rules.user_url(login)
                if url is None:
                    continue
                response = await self._get(url, budget)
                self.profiles += 1
                if response is None:
                    continue
                user, reason = rules.profile(response.body)
                if user is None:
                    state.removed[reason or "github_unreadable"] += 1
                    continue
                # Activity is the newest push, read only for people worth it.
                repos_url = rules.repos_url(login)
                repos_response = await self._get(repos_url, budget) if repos_url else None
                self.repo_reads += 1
                repos = rules.parse_repos(repos_response.body) if repos_response else None
                person, reason = rules.to_person(
                    response.body,
                    repos=repos,
                    seen_at=self._clock(),
                    max_quote_chars=self._policy.max_quote_chars,
                    max_context_chars=self._policy.max_context_chars,
                    now=self._clock(),
                )
                if person is None:
                    state.removed[reason or "github_unreadable"] += 1
                    continue
                state.people.append(person)
        except _Stopped as stop:
            state.notes.append(str(stop))

    async def _get(self, url: str, budget: JobBoardBudget) -> FetchedResponse | None:
        """None for a missing user. Raises _Stopped when GitHub says stop."""
        assert self._fetcher is not None
        for attempt in range(2):
            try:
                response = await self._fetcher.fetch(
                    url,
                    budget=budget,
                    allowed_hosts=frozenset({rules.API_HOST}),
                    accept_content_types=("application/json",),
                )
            except Exception as exc:  # noqa: BLE001 - a broken call stops GitHub, not the search
                logger.warning(
                    "people_search.github_failed",
                    extra={"extra_fields": {"error": type(exc).__name__}},
                )
                raise _Stopped(FAILED_NOTE) from None
            if response.status_code in (403, 429):
                logger.info(
                    "people_search.github_rate_limited",
                    extra={
                        "extra_fields": {
                            "status": response.status_code,
                            "remaining": response.rate_limit_remaining,
                            "retry_after": response.retry_after,
                        }
                    },
                )
                raise _Stopped(RATE_LIMITED_NOTE)
            if response.status_code >= 500 and attempt == 0:
                continue
            if response.status_code >= 500:
                raise _Stopped(FAILED_NOTE)
            return response if response.is_success else None
        return None

    def usage(self) -> dict[str, int]:
        return {
            "github_searches": self.searches,
            "github_profiles": self.profiles,
            "github_repo_reads": self.repo_reads,
        }
