"""Investor portfolios (inroad-docs proposals/investor-portfolios-2026-11-14.md):
read each investor's own portfolio page, keep who it lists, and find the job
boards of companies new to us.

1. **Reading.** An investor is read when its last read is a week old (or
   never). robots.txt first; then the page, and for a `script` reader the
   page's own scripts. A read that finds under half of what the last one
   found is treated as a broken reader, not as companies leaving: nothing
   about entries changes and the outcome says so.
2. **Recording.** The first read is the baseline (investment dates
   unknown). A company that appears later is new to the portfolio and
   starts a funding round in the index, dated the day it was first seen.
3. **Job boards.** Companies whose home and careers pages were not read
   yet are read (robots.txt first, the domain and its www host only), their
   job board links found, and those boards scanned into the job index -
   which company discovery and "recently funded" already read. A cap per
   run keeps the backfill gentle."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_factory
from app.core.logging import exception_fields
from app.db import funding_rounds as rounds_db
from app.db import portfolio as portfolio_db
from app.db.transaction_limits import db_clock
from app.discovery import board_identity
from app.discovery.portfolio_page import (
    PortfolioEntry,
    entries_from_links,
    entries_from_script,
    script_urls,
)
from app.discovery.robots_policy import RobotsPolicy
from app.discovery.scope_policy import registrable_domain
from app.domain.budget import FeedBudget, JobBoardBudget
from app.domain.funding import DateBasis, RoundFacts
from app.domain.investors import INVESTORS, Investor, PortfolioReader
from app.domain.job_board import (
    DEFAULT_JOB_BOARD_POLICY,
    BoardDiscoverySource,
    BoardRef,
    DiscoveredBoard,
)
from app.domain.signal_policy import SignalFetchPolicy
from app.jobs.described_jobs import DbDescribedJobs
from app.jobs.refresh_job_index import IndexRefreshSink
from app.net.fetcher import SafeFetcher
from app.services.candidate_proof import PageReader
from app.services.job_ingestion import JobIngestionService
from app.signals.identity_match import PLATFORM_DOMAINS
from app.utils.domain import research_target

logger = logging.getLogger(__name__)

READ_EVERY = timedelta(days=7)
# Below this share of the last read's count, a read is a broken reader.
MIN_SHARE_OF_LAST = 0.5
BOARD_CHECKS_PER_RUN = 60
BOARD_CHECK_CONCURRENCY = 4
_PAGE = ("text/html", "application/xhtml+xml")
_SCRIPT = ("application/javascript", "text/javascript", "application/x-javascript")
# Portfolio pages and one-page sites' bundles run to a few MB.
FETCH_POLICY = SignalFetchPolicy(
    max_response_bytes=4 * 1024 * 1024, max_decompressed_bytes=16 * 1024 * 1024
)


@dataclass
class InvestorReport:
    slug: str
    outcome: str  # complete, baseline, suspect, blocked, failed
    entries: int = 0
    added: int = 0
    missing: int = 0
    gone: int = 0


@dataclass
class IntakeReport:
    investors: list[InvestorReport] = field(default_factory=list)
    companies_checked: int = 0
    companies_with_boards: int = 0
    boards_scanned: int = 0


class PortfolioIntake:
    def __init__(
        self,
        *,
        investors: Sequence[Investor] = INVESTORS,
        sessions: Callable[[], AsyncSession] = async_session_factory,
        fetcher_factory: Callable[[], SafeFetcher] = lambda: SafeFetcher(FETCH_POLICY),
        board_checks: int = BOARD_CHECKS_PER_RUN,
        scan_boards: bool = True,
    ) -> None:
        self._investors = investors
        self._sessions = sessions
        self._fetcher_factory = fetcher_factory
        self._board_checks = board_checks
        self._scan_boards = scan_boards

    async def run(self, *, force: bool = False) -> IntakeReport:
        report = IntakeReport()
        for investor in self._investors:
            if force or await self._due(investor):
                report.investors.append(await self._read(investor))
        await self._check_boards(report)
        logger.info(
            "portfolio.intake",
            extra={
                "extra_fields": {
                    "investors": [vars(item) for item in report.investors],
                    "companies_checked": report.companies_checked,
                    "companies_with_boards": report.companies_with_boards,
                }
            },
        )
        return report

    async def _due(self, investor: Investor) -> bool:
        async with self._sessions() as db:
            state = await portfolio_db.last_read(db, slug=investor.slug)
            now = await db_clock(db)
        return state is None or now - state.last_read_at >= READ_EVERY

    async def _read(self, investor: Investor) -> InvestorReport:
        try:
            entries = await self._entries(investor)
        except _Blocked:
            return await self._failed(investor, "blocked")
        except Exception as exc:  # noqa: BLE001 - one investor must not stop the others
            logger.warning("portfolio.read_failed", extra={"extra_fields": exception_fields(exc)})
            return await self._failed(investor, "failed")
        async with self._sessions() as db:
            now = await db_clock(db)
            last = await portfolio_db.last_read(db, slug=investor.slug)
            if (
                last is not None
                and last.last_entries
                and (len(entries) < last.last_entries * MIN_SHARE_OF_LAST)
            ):
                await portfolio_db.record_failed_read(
                    db, slug=investor.slug, outcome="suspect", now=now
                )
                await db.commit()
                return InvestorReport(investor.slug, "suspect", entries=len(entries))
            result = await portfolio_db.apply_read(db, slug=investor.slug, entries=entries, now=now)
            for entry_id, domain, name in result.added:
                await rounds_db.record(
                    db,
                    portfolio_entry_id=entry_id,
                    domain=domain,
                    company_name=name,
                    facts=RoundFacts(stage=None, amount_usd=None),
                    announced_on=now.date(),
                    basis=DateBasis.OBSERVED,
                )
            await db.commit()
        return InvestorReport(
            investor.slug,
            "baseline" if result.baseline else "complete",
            entries=result.seen,
            added=len(result.added),
            missing=result.missing,
            gone=result.gone,
        )

    async def _failed(self, investor: Investor, outcome: str) -> InvestorReport:
        async with self._sessions() as db:
            await portfolio_db.record_failed_read(
                db, slug=investor.slug, outcome=outcome, now=await db_clock(db)
            )
            await db.commit()
        return InvestorReport(investor.slug, outcome)

    async def _entries(self, investor: Investor) -> list[PortfolioEntry]:
        host = (urlsplit(investor.portfolio_url).hostname or "").lower()
        bare = host.removeprefix("www.")
        hosts = frozenset({bare, f"www.{bare}"})
        budget = FeedBudget(max_requests=20, deadline_seconds=120.0)
        fetcher = self._fetcher_factory()
        try:
            robots = await _robots(fetcher, host, hosts, budget)
            if not robots.is_allowed(urlsplit(investor.portfolio_url).path or "/"):
                raise _Blocked
            page = await fetcher.fetch(
                investor.portfolio_url,
                budget=budget,
                accept_content_types=_PAGE,
                allowed_hosts=hosts,
            )
            if not page.is_success:
                raise RuntimeError(f"portfolio page answered {page.status_code}")
            html = page.body.decode("utf-8", errors="replace")
            if investor.reader is PortfolioReader.LINKS:
                return entries_from_links(html, page.url)
            found: dict[str, PortfolioEntry] = {}
            for url in script_urls(html, page.url):
                if not robots.is_allowed(urlsplit(url).path or "/"):
                    continue
                script = await fetcher.fetch(
                    url, budget=budget, accept_content_types=_SCRIPT, allowed_hosts=hosts
                )
                if script.is_success:
                    text = script.body.decode("utf-8", errors="replace")
                    for entry in entries_from_script(text, page.url):
                        found.setdefault(entry.domain, entry)
            return list(found.values())
        finally:
            await fetcher.aclose()

    async def _check_boards(self, report: IntakeReport) -> None:
        async with self._sessions() as db:
            domains = await portfolio_db.domains_to_check(db, limit=self._board_checks)
        if not domains:
            return
        fetcher = SafeFetcher(DEFAULT_JOB_BOARD_POLICY)
        semaphore = asyncio.Semaphore(BOARD_CHECK_CONCURRENCY)
        found: dict[BoardRef, tuple[str, DiscoveredBoard]] = {}
        try:
            # The redirect check, robots.txt, home and careers per company.
            page_policy = replace(
                DEFAULT_JOB_BOARD_POLICY,
                max_total_requests=5 * len(domains) + 10,
                # About 2.5 s per company at BOARD_CHECK_CONCURRENCY, never under 10 minutes.
                overall_timeout_seconds=max(600.0, 2.5 * len(domains)),
            )
            reader = PageReader(fetcher, page_policy)
            reader_budget = JobBoardBudget(page_policy)

            async def check(domain: str) -> None:
                async with semaphore:
                    site = await _site_domain(fetcher, domain, reader_budget)
                    try:
                        pages = await reader.site_pages(site)
                    except Exception as exc:  # noqa: BLE001 - an unreadable site has no boards
                        logger.info(
                            "portfolio.site_unreadable",
                            extra={"extra_fields": exception_fields(exc)},
                        )
                        pages = []
                boards = 0
                for url, html, is_careers in pages:
                    source = (
                        BoardDiscoverySource.CAREERS_PAGE_LINK
                        if is_careers
                        else BoardDiscoverySource.SITE_LINK
                    )
                    for ref in board_identity.site_board_refs(html, url):
                        if ref not in found:
                            boards += 1
                            found[ref] = (
                                site,
                                DiscoveredBoard(ref=ref, source=source, discovered_from_url=url),
                            )
                async with self._sessions() as db:
                    await portfolio_db.mark_checked(
                        db,
                        domain=domain,
                        boards=boards,
                        now=await db_clock(db),
                        site_domain=site if site != domain else None,
                    )
                    await db.commit()
                report.companies_checked += 1
                report.companies_with_boards += int(boards > 0)

            await asyncio.gather(*(check(domain) for domain in domains))
        finally:
            await fetcher.aclose()
        if found and self._scan_boards:
            boards = [board for _, board in found.values()]
            policy = replace(
                DEFAULT_JOB_BOARD_POLICY, max_boards=len(boards), overall_timeout_seconds=480.0
            )
            await JobIngestionService(
                policy=policy, described=DbDescribedJobs(async_session_factory)
            ).run(boards, IndexRefreshSink({ref: domain for ref, (domain, _) in found.items()}))
            report.boards_scanned = len(boards)


async def _site_domain(fetcher: SafeFetcher, domain: str, budget: JobBoardBudget) -> str:
    """Where the listed site lives now: an investor lists "alan.eu", whose
    homepage redirects to alan.com. The site's own redirect is followed,
    with SafeFetcher's network checks on every hop; anything else keeps the
    listed domain."""
    try:
        response = await fetcher.fetch(
            f"https://{domain}/", budget=budget, accept_content_types=_PAGE
        )
    except Exception:  # noqa: BLE001 - an unreachable site keeps its listed domain
        return domain
    landed = research_target(registrable_domain((urlsplit(response.url).hostname or "").lower()))
    if landed is None or landed in PLATFORM_DOMAINS:
        return domain
    return landed


class _Blocked(Exception):
    """robots.txt does not allow the portfolio page."""


async def _robots(
    fetcher: SafeFetcher, host: str, hosts: frozenset[str], budget: FeedBudget
) -> RobotsPolicy:
    try:
        response = await fetcher.fetch(
            f"https://{host}/robots.txt", budget=budget, allowed_hosts=hosts
        )
    except Exception:  # noqa: BLE001 - unreachable robots.txt never blocks (RFC 9309)
        return RobotsPolicy.allow_all()
    if response.is_success:
        return RobotsPolicy.parse(response.body.decode("utf-8", errors="replace"))
    return RobotsPolicy.allow_all()
