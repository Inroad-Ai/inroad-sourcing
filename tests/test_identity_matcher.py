"""SiteNameMatcher (app/services/identity_matcher.py) against fake company
sites: what it fetches, in what order, and the decision and proof each
answer leads to. No real request is made; every site is synthetic."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest

from app.domain.budget import FeedBudget
from app.domain.signal_identity import (
    Mention,
    MentionLink,
    ProofKind,
    ProofStep,
    ResolutionMethod,
    ResolutionStatus,
)
from app.domain.signal_policy import DEFAULT_IDENTITY_MATCH_POLICY
from app.domain.signals import SignalFailureCode
from app.services.identity_matcher import RESOLVER_VERSION, MatchStopped, SiteNameMatcher
from tests.mock_transport import streaming_response

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=UTC)
HTML = {"content-type": "text/html; charset=utf-8"}
TEXT = {"content-type": "text/plain"}


def homepage(*, site_name: str | None = None, title: str | None = None) -> httpx.Response:
    meta = f'<meta property="og:site_name" content="{site_name}">' if site_name else ""
    head = f"<title>{title}</title>" if title else ""
    return httpx.Response(200, content=f"<html><head>{meta}{head}</head></html>", headers=HTML)


def robots(body: str = "User-agent: *\nAllow: /\n", status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body.encode(), headers=TEXT)


class FakeSites(httpx.AsyncBaseTransport):
    """Answers from `pages`, keyed by URL; anything else is a 404."""

    def __init__(self, pages: dict[str, httpx.Response | Exception]) -> None:
        self.pages = pages
        self.requested: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)
        answer = self.pages.get(url, httpx.Response(404, content=b"", headers=TEXT))
        if isinstance(answer, Exception):
            raise answer
        return streaming_response(
            answer.status_code, content=answer.content, headers=answer.headers
        )


def site(domain: str, page: httpx.Response, rules: httpx.Response | None = None) -> dict:
    return {f"https://{domain}/robots.txt": rules or robots(), f"https://{domain}/": page}


def mention(*urls: str, name: str = "Acme") -> Mention:
    return Mention(name, links=tuple(MentionLink(url, url.split("/")[2]) for url in urls))


def matcher(sites: FakeSites, **policy) -> SiteNameMatcher:
    return SiteNameMatcher(
        policy=replace(DEFAULT_IDENTITY_MATCH_POLICY, **policy), transport=sites, clock=lambda: NOW
    )


def budget(max_requests: int = 50) -> FeedBudget:
    return FeedBudget(max_requests=max_requests, deadline_seconds=30.0)


async def test_a_site_that_names_itself_as_the_post_does_resolves_with_its_proof():
    sites = FakeSites(site("acme.com", homepage(site_name="Acme, Inc.")))
    result = await matcher(sites).match(mention("https://careers.acme.com/jobs"), budget())

    decision = result.resolution
    assert (decision.status, result.reason) == (ResolutionStatus.RESOLVED, "matched")
    assert decision.domain == "acme.com"
    assert decision.proof == (
        ProofStep(ProofKind.ITEM_LINK, "https://careers.acme.com/jobs"),
        ProofStep(ProofKind.SITE_URL, "https://acme.com/"),
        ProofStep(ProofKind.SITE_NAME, "Acme, Inc."),
    )
    assert (decision.method, decision.resolver_version) == (
        ResolutionMethod.ITEM_LINK_SITE_NAME,
        RESOLVER_VERSION,
    )
    assert decision.decided_at == NOW
    # robots.txt before the homepage, and nothing else.
    assert sites.requested == ["https://acme.com/robots.txt", "https://acme.com/"]


async def test_a_site_that_names_someone_else_is_rejected():
    sites = FakeSites(site("news.com", homepage(site_name="Daily News", title="Acme")))
    result = await matcher(sites).match(mention("https://news.com/acme-raises"), budget())
    assert (result.resolution.status, result.reason) == (ResolutionStatus.REJECTED, "name_mismatch")
    assert result.resolution.domain == "news.com"
    assert result.resolution.proof[-1] == ProofStep(ProofKind.SITE_NAME, "Daily News")


async def test_without_a_declared_name_only_an_exact_title_resolves():
    sites = FakeSites(site("acme.com", homepage(title="Acme | Robots for farms")))
    result = await matcher(sites).match(mention("https://acme.com/"), budget())
    assert (result.resolution.status, result.reason) == (ResolutionStatus.RESOLVED, "matched_title")
    assert result.resolution.proof[-1] == ProofStep(ProofKind.SITE_TITLE, "Acme")


async def test_a_title_that_does_not_match_settles_nothing():
    sites = FakeSites(site("acme.com", homepage(title="Robots for farms")))
    result = await matcher(sites).match(mention("https://acme.com/"), budget())
    assert (result.resolution.status, result.reason) == (ResolutionStatus.AMBIGUOUS, "no_site_name")
    assert [step.kind for step in result.resolution.proof] == [
        ProofKind.ITEM_LINK,
        ProofKind.SITE_URL,
    ]


async def test_a_redirect_to_www_is_followed():
    sites = FakeSites(
        {
            "https://acme.com/robots.txt": robots(),
            "https://acme.com/": httpx.Response(301, headers={"location": "https://www.acme.com/"}),
            "https://www.acme.com/": homepage(site_name="Acme"),
        }
    )
    result = await matcher(sites).match(mention("https://acme.com/"), budget())
    assert result.resolution.status is ResolutionStatus.RESOLVED
    assert result.resolution.proof[1] == ProofStep(ProofKind.SITE_URL, "https://www.acme.com/")


async def test_a_redirect_to_another_site_is_not_followed():
    sites = FakeSites(
        {
            "https://acme.com/robots.txt": robots(),
            "https://acme.com/": httpx.Response(301, headers={"location": "https://globex.com/"}),
            "https://globex.com/": homepage(site_name="Acme"),
        }
    )
    result = await matcher(sites).match(mention("https://acme.com/"), budget())
    assert (result.resolution.status, result.reason) == (ResolutionStatus.AMBIGUOUS, "unreachable")
    assert "https://globex.com/" not in sites.requested


@pytest.mark.parametrize(
    "rules",
    [
        robots("User-agent: *\nDisallow: /\n"),
        robots("User-agent: IntroleeSourcingBot\nDisallow: /\n"),
        robots(status=503),
        robots(status=429),
    ],
)
async def test_a_homepage_robots_does_not_allow_is_never_fetched(rules):
    sites = FakeSites(site("acme.com", homepage(site_name="Acme"), rules))
    result = await matcher(sites).match(mention("https://acme.com/"), budget())
    assert (result.resolution.status, result.reason) == (ResolutionStatus.AMBIGUOUS, "robots")
    assert "https://acme.com/" not in sites.requested


async def test_no_robots_file_means_no_rules():
    sites = FakeSites(site("acme.com", homepage(site_name="Acme"), robots(status=404)))
    result = await matcher(sites).match(mention("https://acme.com/"), budget())
    assert result.resolution.status is ResolutionStatus.RESOLVED


async def test_no_usable_link_is_rejected_without_a_request():
    sites = FakeSites({})
    result = await matcher(sites).match(mention("https://github.com/acme"), budget())
    assert (result.resolution.status, result.reason) == (ResolutionStatus.REJECTED, "no_candidate")
    assert result.resolution.domain is None and result.resolution.proof == ()
    assert sites.requested == []


async def test_the_next_link_is_tried_when_the_first_names_someone_else():
    sites = FakeSites(
        site("news.com", homepage(site_name="Daily News"))
        | site("acme.com", homepage(site_name="Acme"))
    )
    result = await matcher(sites).match(
        mention("https://news.com/story", "https://acme.com/"), budget()
    )
    assert result.resolution.status is ResolutionStatus.RESOLVED
    assert result.resolution.domain == "acme.com"


async def test_an_unreadable_site_outranks_a_mismatch_because_it_can_still_change():
    sites = FakeSites(site("news.com", homepage(site_name="Daily News")))
    result = await matcher(sites).match(
        mention("https://news.com/story", "https://acme.com/"), budget()
    )
    assert result.resolution.status is ResolutionStatus.AMBIGUOUS
    assert result.resolution.domain == "acme.com"


async def test_only_the_first_candidates_are_tried():
    sites = FakeSites(site("c.com", homepage(site_name="Acme")))
    result = await matcher(sites, max_candidates=2).match(
        mention("https://a.com/", "https://b.com/", "https://c.com/"), budget()
    )
    assert result.resolution.status is ResolutionStatus.AMBIGUOUS
    assert not any("c.com" in url for url in sites.requested)


async def test_running_out_of_budget_decides_nothing():
    sites = FakeSites(site("acme.com", homepage(site_name="Acme")))
    with pytest.raises(MatchStopped) as stopped:
        await matcher(sites).match(mention("https://acme.com/"), budget(max_requests=1))
    assert stopped.value.code is SignalFailureCode.BUDGET_EXHAUSTED


async def test_a_site_that_breaks_unexpectedly_leaves_the_mention_undecided():
    sites = FakeSites({"https://acme.com/robots.txt": RuntimeError("boom")})
    result = await matcher(sites).match(mention("https://acme.com/"), budget())
    assert (result.resolution.status, result.reason) == (
        ResolutionStatus.AMBIGUOUS,
        "unexpected_error",
    )
