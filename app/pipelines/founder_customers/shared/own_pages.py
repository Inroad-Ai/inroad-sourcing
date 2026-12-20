"""Reads a page with our own fetcher, robots.txt first. Every step that
reads a customer's or competitor's website starts here; Olostep reads a page
only after this says it was read but had no usable text, and never after it
says "refused" or "failed"."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal
from urllib.parse import urlsplit

from app.discovery.robots_policy import RobotsPolicy
from app.domain.budget import JobBoardBudget
from app.domain.job_board import DEFAULT_JOB_BOARD_POLICY, JobBoardPolicy
from app.net.fetcher import SafeFetcher

READ_POLICY: JobBoardPolicy = replace(
    DEFAULT_JOB_BOARD_POLICY,
    max_total_requests=700,
    overall_timeout_seconds=120.0,
    connect_timeout_seconds=5.0,
    read_timeout_seconds=8.0,
    max_response_bytes=2 * 1024 * 1024,
    max_decompressed_bytes=4 * 1024 * 1024,
)
_HTML = ("text/html", "application/xhtml+xml")
# The site said no: reading it another way would ignore its answer.
_REFUSED_STATUS = (401, 403)

Outcome = Literal["read", "refused", "failed"]


@dataclass(frozen=True)
class OwnPage:
    url: str
    html: str | None
    outcome: Outcome


class OwnPages:
    def __init__(self, fetcher: SafeFetcher, policy: JobBoardPolicy = READ_POLICY) -> None:
        self._fetcher = fetcher
        self._policy = policy
        self._budget = JobBoardBudget(policy)
        self._robots: dict[str, RobotsPolicy] = {}

    async def aclose(self) -> None:
        await self._fetcher.aclose()

    def reset(self) -> None:
        """A new request budget, for the next batch of reads."""
        self._budget = JobBoardBudget(self._policy)
        self._robots = {}

    async def read(self, url: str) -> OwnPage:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if not host:
            return OwnPage(url, None, "failed")
        bare = host.removeprefix("www.")
        hosts = frozenset({bare, f"www.{bare}"})
        robots = await self._robots_for(host, hosts)
        if not robots.is_allowed(parts.path or "/"):
            return OwnPage(url, None, "refused")
        try:
            response = await self._fetcher.fetch(
                url,
                budget=self._budget,
                accept_content_types=_HTML,
                allowed_hosts=hosts,
                allow_redirect=lambda to: robots.is_allowed(urlsplit(to).path or "/"),
            )
        except Exception:  # noqa: BLE001 - an unreadable page is no evidence
            return OwnPage(url, None, "failed")
        if response.status_code in _REFUSED_STATUS:
            return OwnPage(url, None, "refused")
        if not response.is_success:
            return OwnPage(url, None, "failed")
        return OwnPage(url, response.body.decode("utf-8", errors="replace"), "read")

    async def _robots_for(self, host: str, hosts: frozenset[str]) -> RobotsPolicy:
        if host in self._robots:
            return self._robots[host]
        try:
            response = await self._fetcher.fetch(
                f"https://{host}/robots.txt", budget=self._budget, allowed_hosts=hosts
            )
        except Exception:  # noqa: BLE001 - unreachable robots.txt never blocks (RFC 9309)
            policy = RobotsPolicy.allow_all()
        else:
            policy = (
                RobotsPolicy.parse(response.body.decode("utf-8", errors="replace"))
                if response.is_success
                else RobotsPolicy.allow_all()
            )
        self._robots[host] = policy
        return policy
