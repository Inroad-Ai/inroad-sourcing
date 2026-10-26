"""Decides which domain, if any, a mention is (DESIGN.md section 19), by the
`item_link_site_name` method: a link in the item must lead to a site whose
own name - its `og:site_name` or JSON-LD Organization name - is the
mentioned name. Only a site that declares no name is judged by its homepage
title, and then only an exact match counts. Body text is never read.

For each candidate domain (app/signals/identity_match.py), robots.txt is
read first and must allow the homepage; the homepage is then fetched
pinned to the domain and its www variant, so a redirect anywhere else is
refused rather than followed. Every request goes through SafeFetcher and is
charged to the caller's budget. Running out of budget or time stops the
match without a decision, so it is tried again later; anything else ends
in one: resolved (a name matched), rejected (the site names someone else,
or there is no usable link) or ambiguous (the site could not be read, or
names itself only in a title that does not match)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from app.core.logging import exception_fields
from app.discovery.robots_policy import RobotsPolicy
from app.domain.budget import FeedBudget, SignalBudgetExceededError
from app.domain.signal_identity import (
    MAX_MENTION_NAME_CHARS,
    Mention,
    ProofKind,
    ProofStep,
    Resolution,
    ResolutionMethod,
    ResolutionStatus,
)
from app.domain.signal_policy import DEFAULT_IDENTITY_MATCH_POLICY, IdentityMatchPolicy
from app.domain.signals import SignalFailureCode
from app.net.fetcher import FetchedResponse, FetchError, SafeFetcher
from app.signals.article import parse_article
from app.signals.identity_match import (
    SiteCandidate,
    matching_site_name,
    matching_title,
    site_candidates,
)

logger = logging.getLogger(__name__)

RESOLVER_VERSION = "site-name-v1"
_HTML = ("text/html", "application/xhtml+xml")


class MatchStopped(Exception):
    """The budget or deadline ran out: no decision was made."""

    def __init__(self, code: SignalFailureCode) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class MatchResult:
    resolution: Resolution
    # Why, for logs and measurement only: no_candidate, robots, unreachable,
    # unexpected_error, no_site_name, name_mismatch, matched or matched_title.
    reason: str


class SiteNameMatcher:
    def __init__(
        self,
        *,
        policy: IdentityMatchPolicy = DEFAULT_IDENTITY_MATCH_POLICY,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._policy = policy
        self._transport = transport
        self._clock = clock

    async def match(self, mention: Mention, budget: FeedBudget) -> MatchResult:
        result = await self._decide(mention, budget)
        logger.info(
            "signals.identity.matched",
            extra={
                "extra_fields": {
                    "status": result.resolution.status.value,
                    "reason": result.reason,
                    "requests_made": budget.requests_made,
                }
            },
        )
        return result

    async def _decide(self, mention: Mention, budget: FeedBudget) -> MatchResult:
        candidates = site_candidates(mention.links, limit=self._policy.max_candidates)
        if not candidates:
            return self._result(ResolutionStatus.REJECTED, "no_candidate")
        unsettled: list[MatchResult] = []
        async with self._fetcher() as fetcher:
            for candidate in candidates:
                result = await self._checked(fetcher, mention, candidate, budget)
                if result.resolution.status is ResolutionStatus.RESOLVED:
                    return result
                unsettled.append(result)
        # A site that could not be read may still be the company's; one that
        # names someone else is not. Prefer the decision that can change.
        ambiguous = (r for r in unsettled if r.resolution.status is ResolutionStatus.AMBIGUOUS)
        return next(ambiguous, unsettled[0])

    async def _checked(
        self, fetcher: SafeFetcher, mention: Mention, candidate: SiteCandidate, budget: FeedBudget
    ) -> MatchResult:
        """One site that misbehaves in a way nothing anticipated is that
        site's problem: it leaves the mention undecided, never the batch."""
        try:
            return await self._check(fetcher, mention, candidate, budget)
        except MatchStopped:
            raise
        except Exception as exc:  # noqa: BLE001 - a site's content must not end the intake
            logger.warning(
                "signals.identity.unexpected_error", extra={"extra_fields": exception_fields(exc)}
            )
            return self._result(ResolutionStatus.AMBIGUOUS, "unexpected_error", candidate)

    async def _check(
        self, fetcher: SafeFetcher, mention: Mention, candidate: SiteCandidate, budget: FeedBudget
    ) -> MatchResult:
        hosts = frozenset({candidate.domain, f"www.{candidate.domain}"})
        robots = await self._robots(fetcher, candidate.domain, hosts, budget)
        if robots is None or not robots.is_allowed("/"):
            return self._result(ResolutionStatus.AMBIGUOUS, "robots", candidate)

        homepage = await self._get(
            fetcher,
            f"https://{candidate.domain}/",
            budget,
            hosts=hosts,
            accept=_HTML,
            allow_redirect=lambda url: robots.is_allowed(urlsplit(url).path or "/"),
        )
        if homepage is None or not homepage.is_success:
            return self._result(ResolutionStatus.AMBIGUOUS, "unreachable", candidate)

        page = await asyncio.to_thread(
            parse_article, homepage.body.decode("utf-8", errors="replace"), url=homepage.url
        )
        names = [name for name in page.site_names if 0 < len(name) <= MAX_MENTION_NAME_CHARS]
        proof: tuple[ProofStep, ...] = (
            ProofStep(ProofKind.ITEM_LINK, candidate.link.url),
            ProofStep(ProofKind.SITE_URL, homepage.url),
        )
        if names:
            matched = matching_site_name(mention.name, names, label=candidate.label)
            if matched is None:
                proof += (ProofStep(ProofKind.SITE_NAME, names[0]),)
                return self._result(ResolutionStatus.REJECTED, "name_mismatch", candidate, proof)
            proof += (ProofStep(ProofKind.SITE_NAME, matched),)
            return self._result(ResolutionStatus.RESOLVED, "matched", candidate, proof)
        titled = matching_title(mention.name, page.title) if page.title else None
        if titled is None:
            return self._result(ResolutionStatus.AMBIGUOUS, "no_site_name", candidate, proof)
        proof += (ProofStep(ProofKind.SITE_TITLE, titled),)
        return self._result(ResolutionStatus.RESOLVED, "matched_title", candidate, proof)

    async def _robots(
        self, fetcher: SafeFetcher, domain: str, hosts: frozenset[str], budget: FeedBudget
    ) -> RobotsPolicy | None:
        """RFC 9309: a 4xx means no rules; a 5xx, 429 or no answer means the
        site cannot be read now (None)."""
        response = await self._get(fetcher, f"https://{domain}/robots.txt", budget, hosts=hosts)
        if response is None or response.status_code == 429 or response.status_code >= 500:
            return None
        if 400 <= response.status_code < 500:
            return RobotsPolicy.allow_all()
        if not response.is_success:
            return None
        return RobotsPolicy.parse(response.body.decode("utf-8", errors="replace"))

    async def _get(
        self,
        fetcher: SafeFetcher,
        url: str,
        budget: FeedBudget,
        *,
        hosts: frozenset[str],
        accept: tuple[str, ...] | None = None,
        allow_redirect: Callable[[str], bool] | None = None,
    ) -> FetchedResponse | None:
        """The response, or None when the site could not be reached."""
        try:
            return await asyncio.wait_for(
                fetcher.fetch(
                    url,
                    budget=budget,
                    accept_content_types=accept,
                    allowed_hosts=hosts,
                    allow_redirect=allow_redirect,
                ),
                timeout=budget.remaining_time(),
            )
        except SignalBudgetExceededError as exc:
            raise MatchStopped(exc.code) from exc
        except TimeoutError as exc:
            raise MatchStopped(SignalFailureCode.DEADLINE_EXCEEDED) from exc
        except FetchError:
            return None

    def _result(
        self,
        status: ResolutionStatus,
        reason: str,
        candidate: SiteCandidate | None = None,
        proof: tuple[ProofStep, ...] = (),
    ) -> MatchResult:
        resolution = Resolution(
            status=status,
            method=ResolutionMethod.ITEM_LINK_SITE_NAME,
            decided_at=self._clock(),
            resolver_version=RESOLVER_VERSION,
            domain=candidate.domain if candidate else None,
            proof=proof,
        )
        return MatchResult(resolution=resolution, reason=reason)

    @contextlib.asynccontextmanager
    async def _fetcher(self) -> AsyncIterator[SafeFetcher]:
        fetcher = SafeFetcher(self._policy.fetch, transport=self._transport)
        try:
            yield fetcher
        finally:
            await fetcher.aclose()
