"""Proves discovery candidates before they are returned: reads each
candidate's posting from its own ATS board, and shows which domain owns that
board. A candidate either leaves with a proven domain and a posting that is
still listed, or is rejected with the reason.

Domain proof, cheapest and strongest first, no Olostep call until the last:

1. the board is already associated with a domain (sourcing.domain_job_boards);
2. the board's public page names the company's site;
3. a posting on the board links a site whose name matches the company;
4. the site the board is named after, or one a name search finds, links or
   embeds the board on its home or careers page.

A candidate found by name only (a job-board listing, a search title) or by
its own careers page has no board yet: its site is read first, and the board
it links is what gets read and proven.

Every proven board's scan is handed to `record`, so this service's job index
(job_postings, domain_job_boards) grows with each match. This service never
touches Postgres itself."""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import replace
from typing import Protocol, TypeVar
from urllib.parse import urljoin, urlsplit

from app.ats.detector import detect_board
from app.ats.normalize import html_to_text
from app.discovery import board_identity
from app.discovery import uk_sponsor_register as uk_register
from app.discovery.company_candidates import choice_order, relevant_title, role_closeness
from app.discovery.listed_jobs import as_listed
from app.discovery.robots_policy import RobotsPolicy
from app.discovery.visa_statement import (
    Statement,
    header_visa,
    relocation_support,
    visa_sponsorship,
)
from app.domain.budget import JobBoardBudget
from app.domain.company_discovery import Candidate, CandidateSource, RejectReason, Resolution
from app.domain.job_board import (
    BoardDiscoverySource,
    BoardRef,
    BoardScan,
    DiscoveredBoard,
    JobBoardPolicy,
    JobProvider,
    NormalizedJob,
    ScanOutcome,
    ScanReason,
)
from app.net.fetcher import SafeFetcher
from app.utils.timing import StageTimings

logger = logging.getLogger(__name__)
T = TypeVar("T")

KnownBoardLookup = Callable[[str, str], Awaitable[str | None]]
# domain -> [(Hacker News hiring post header, post url)]
HnHeaders = Callable[[str], Awaitable[list[tuple[str, str]]]]
# register name keys -> on the UK register of licensed sponsors
UkSponsorLookup = Callable[[list[str]], Awaitable[bool]]
# (careers page text, page url, roles) -> the openings it lists for them
CareersReader = Callable[[str, str, tuple[str, ...]], Awaitable[list[NormalizedJob]]]
# A candidate's name -> domains to check (a capped, paid name search)
NameDomains = Callable[[Candidate], Awaitable[list[str]]]
PlaceFit = Callable[[NormalizedJob], float]
OnProven = Callable[[Candidate], Awaitable[None]]
RecordScan = Callable[[str, DiscoveredBoard, BoardScan], Awaitable[None]]

_HTML = ("text/html", "application/xhtml+xml")
_CAREERS_WORDS = ("career", "jobs", "join", "work-with-us", "hiring", "openings")
_CAREERS_HOSTS = frozenset({"careers", "career", "jobs", "join", "work"})
_MAX_DOMAINS_PER_NAME = 2
_DOMAIN_CHECK_TIMEOUT = 5.0
_PARKED_PHRASES = (
    "this domain is for sale",
    "buy this domain",
    "parked by",
    "domain parking",
)
_PROVEN_SOURCE = {
    Resolution.CAREERS_PAGE_LINK: BoardDiscoverySource.CAREERS_PAGE_LINK,
    Resolution.BOARD_SITE_LINK: BoardDiscoverySource.BOARD_SITE_LINK,
    Resolution.SITE_LINK: BoardDiscoverySource.SITE_LINK,
    Resolution.POSTING_LINK: BoardDiscoverySource.POSTING_LINK,
    # Already associated: the weakest source never downgrades the stored one
    # (job_ingest keeps the stronger), so the scan refreshes jobs only.
    Resolution.KNOWN_BOARD: BoardDiscoverySource.POSTING_LINK,
}


class BoardScanner(Protocol):
    async def scan_boards(
        self,
        refs: Sequence[BoardRef],
        *,
        prefer: Callable[[str], bool] | None = None,
        search: str | None = None,
    ) -> dict[BoardRef, BoardScan]: ...


class Pages(Protocol):
    async def board_page(self, url: str) -> str | None: ...

    async def site_pages(self, domain: str) -> list[tuple[str, str, bool]]: ...

    async def check_domain_reachable(self, domain: str) -> bool: ...


class PageReader:
    """Board pages (their ATS hosts only) and a company's home and careers
    pages (robots.txt first; the domain, its www host and the subdomain its
    home page links as its careers site)."""

    def __init__(self, fetcher: SafeFetcher, policy: JobBoardPolicy) -> None:
        self._fetcher = fetcher
        self._policy = policy
        self._started: JobBoardBudget | None = None

    @property
    def _budget(self) -> JobBoardBudget:
        """Its clock starts at the first read. Started with the run, slow
        searches spent it and every page then read as missing."""
        if self._started is None:
            self._started = JobBoardBudget(self._policy)
        return self._started

    async def board_page(self, url: str) -> str | None:
        return await self._html(url, frozenset(board_identity.BOARD_PAGE_HOSTS))

    async def site_pages(self, domain: str) -> list[tuple[str, str, bool]]:
        """[(url, html, is_careers_page)]: the home page, then the careers page
        it links (or /careers)."""
        hosts = frozenset({domain, f"www.{domain}"})
        robots = await self._robots(domain, hosts)
        pages: list[tuple[str, str, bool]] = []
        home_url = f"https://{domain}/"
        home = await self._html(home_url, hosts) if robots.is_allowed("/") else None
        careers_url = f"https://{domain}/careers"
        if home is not None:
            pages.append((home_url, home, False))
            careers_url = _careers_link(home, home_url, domain) or careers_url
        careers_host = (urlsplit(careers_url).hostname or domain).lower()
        if careers_host not in hosts:  # its own subdomain: its own robots.txt
            hosts = frozenset({careers_host})
            robots = await self._robots(careers_host, hosts)
        if robots.is_allowed(urlsplit(careers_url).path or "/"):
            careers = await self._careers_html(careers_url, hosts)
            if careers is not None:
                pages.append((careers_url, careers, True))
        return pages

    async def check_domain_reachable(self, domain: str) -> bool:
        """The light check for a register lead with no board: its home page
        answers (robots.txt first, the domain and its www host only, same
        SSRF rules as every other read) and is not a parked or for-sale
        page. It says the site exists, not that anyone is hiring."""
        hosts = frozenset({domain, f"www.{domain}"})
        try:
            async with asyncio.timeout(_DOMAIN_CHECK_TIMEOUT):
                if not (await self._robots(domain, hosts)).is_allowed("/"):
                    return False
                page = await self._html(f"https://{domain}/", hosts)
        except TimeoutError:
            return False
        if page is None:
            return False
        text = (html_to_text(page) or "").lower()
        return not any(phrase in text for phrase in _PARKED_PHRASES)

    async def _robots(self, domain: str, hosts: frozenset[str]) -> RobotsPolicy:
        try:
            response = await self._fetcher.fetch(
                f"https://{domain}/robots.txt", budget=self._budget, allowed_hosts=hosts
            )
        except Exception:  # noqa: BLE001 - unreachable robots.txt never blocks (RFC 9309)
            return RobotsPolicy.allow_all()
        if response.is_success:
            return RobotsPolicy.parse(response.body.decode("utf-8", errors="replace"))
        return RobotsPolicy.allow_all()

    async def _careers_html(self, url: str, hosts: frozenset[str]) -> str | None:
        """A careers address that forwards to a job board ("careers.acme.com" ->
        Workday) names the company's board as plainly as a link would. The
        board is not opened: the forward is returned as that link."""
        board: list[str] = []

        def on_site(target: str) -> bool:
            if detect_board(target) is not None:
                board.append(target)
            return not board

        page = await self._html(url, hosts, allow_redirect=on_site)
        if board:
            return f'<a href="{html_lib.escape(board[0], quote=True)}"></a>'
        return page

    async def _html(
        self,
        url: str,
        hosts: frozenset[str],
        *,
        allow_redirect: Callable[[str], bool] | None = None,
    ) -> str | None:
        try:
            response = await self._fetcher.fetch(
                url,
                budget=self._budget,
                accept_content_types=_HTML,
                allowed_hosts=hosts,
                allow_redirect=allow_redirect,
            )
        except Exception:  # noqa: BLE001 - an unreadable page is no evidence
            return None
        if not response.is_success:
            return None
        return response.body.decode("utf-8", errors="replace")


class CandidateProof:
    """Each candidate runs its own find-board, read-board and prove steps,
    concurrently with the others and under its own deadline, so one slow
    site cannot hold every other candidate back (a stage-by-stage barrier
    did: 2026-10-31, 11 s waiting on one name-only candidate)."""

    def __init__(
        self,
        *,
        scanner: BoardScanner,
        pages: Pages,
        known_board: KnownBoardLookup,
        name_domains: NameDomains,
        record: RecordScan | None = None,
        timings: StageTimings | None = None,
        max_concurrent: int = 6,
        candidate_timeout: float = 12.0,
        hn_headers: HnHeaders | None = None,
        uk_sponsor: UkSponsorLookup | None = None,
        careers: CareersReader | None = None,
    ) -> None:
        self._scanner = scanner
        self._pages = pages
        self._known_board = known_board
        self._name_domains = name_domains
        self._record = record
        self._timings = timings or StageTimings()
        self._limit = asyncio.Semaphore(max_concurrent)
        self._timeout = candidate_timeout
        self._hn_headers = hn_headers
        self._uk_sponsor = uk_sponsor
        self._careers = careers
        self._place: PlaceFit = lambda _job: 0.0
        self._scans: dict[BoardRef, asyncio.Task[BoardScan | None]] = {}
        self._writes: list[asyncio.Task[None]] = []

    async def prove(
        self,
        candidates: Sequence[Candidate],
        roles: tuple[str, ...],
        *,
        relocation: bool = False,
        place: PlaceFit | None = None,
        on_proven: OnProven | None = None,
    ) -> list[Candidate | RejectReason]:
        """Same order as `candidates`. Index candidates that already carry a
        posting and a proof pass through untouched. Index writes run alongside
        and are awaited before returning, so the caller's claim still holds.
        `place` says how well a posting's place suits the person: between two
        postings for the role, the one where they want to work is chosen.
        `on_proven` gets each candidate the moment it passes."""
        self._place = place or (lambda _job: 0.0)
        with self._timings.stage("proof", candidates=len(candidates)) as timing:

            async def check(candidate: Candidate) -> Candidate | RejectReason:
                outcome = await self._timed(candidate, roles, relocation)
                if on_proven is not None and isinstance(outcome, Candidate):
                    await on_proven(outcome)
                return outcome

            outcomes = await self._gather(check(c) for c in candidates)
            if self._writes:
                await asyncio.gather(*self._writes)
            timing["boards"] = len(self._scans)
        return outcomes

    async def _timed(
        self, candidate: Candidate, roles: tuple[str, ...], relocation: bool
    ) -> Candidate | RejectReason:
        try:
            outcome = await asyncio.wait_for(
                self._one(candidate, roles, relocation), timeout=self._timeout
            )
        except TimeoutError:
            return RejectReason.PROOF_TIMEOUT
        if isinstance(outcome, Candidate) and outcome.verified_via is None:
            outcome.verified_via = "ats_proof"
        return outcome

    async def _one(
        self, candidate: Candidate, roles: tuple[str, ...], relocation: bool
    ) -> Candidate | RejectReason:
        if candidate.posting is not None and candidate.resolution is not None:
            return await self._with_evidence(candidate, None) if relocation else candidate
        if candidate.origin == "register" and not candidate.ats_provider:
            return await self._domain_check(candidate)
        located = await self._locate_board(candidate, roles)
        if isinstance(located, RejectReason):
            return located
        if located.posting is not None:  # read off its careers page: no board
            return await self._with_evidence(located, None) if relocation else located
        ref = _ref(located)
        # The board's page is only needed when nothing proves the domain yet:
        # fetched while the listing is read, not after.
        page_url = (
            board_identity.board_page_url(ref, located.posting_id)
            if located.resolution is None
            else None
        )
        page_task = asyncio.ensure_future(self._pages.board_page(page_url)) if page_url else None
        scan = await self._scan(ref, _closest_role(located, roles), roles)
        if scan is None or scan.outcome is ScanOutcome.FAILED:
            _cancel(page_task)
            gone = scan is not None and scan.reason is ScanReason.BOARD_NOT_FOUND
            return RejectReason.CLOSED if gone else RejectReason.BOARD_UNREADABLE
        shown = scan
        if located.listings:
            jobs, listed = as_listed(scan.jobs, located.listings)
            if not listed:
                return RejectReason.CLOSED
            shown = replace(scan, jobs=jobs)
        posting = _choose_posting(located, shown, roles, self._place)
        if isinstance(posting, RejectReason):
            _cancel(page_task)
            return posting
        proven = (
            located
            if located.resolution
            else await self._prove_domain(located, ref, scan, posting, page_task)
        )
        if isinstance(proven, RejectReason):
            return proven
        proven = replace(
            proven,
            posting=posting,
            alternatives=_alternatives(shown, roles, posting, self._place),
            role_titles=_titles(proven, posting),
        )
        self._writes.append(asyncio.ensure_future(self._persist(proven, ref, scan)))
        return await self._with_evidence(proven, scan) if relocation else proven

    async def _domain_check(self, candidate: Candidate) -> Candidate | RejectReason:
        if not candidate.domain or not await self._pages.check_domain_reachable(candidate.domain):
            return RejectReason.DOMAIN_UNREACHABLE
        return replace(
            candidate,
            resolution=Resolution.DOMAIN_CHECK,
            verified_via="domain_check",
            posting=None,
        )

    async def _with_evidence(self, candidate: Candidate, scan: BoardScan | None) -> Candidate:
        """Company-level visa and relocation statements, cheapest source first:
        the board's other postings, Hacker News hiring posts, then the
        careers page. The first explicit statement of each kind wins."""
        found: dict[str, tuple[Statement, str | None]] = {}

        def take(kind: str, statement: Statement, url: str | None) -> None:
            if statement is not Statement.NOT_STATED and kind not in found:
                found[kind] = (statement, url)

        jobs = scan.jobs if scan else [j for j in (candidate.posting, *candidate.alternatives) if j]
        for job in jobs:
            take("visa", visa_sponsorship(job.description_text), job.source_url)
            take("relocation", relocation_support(job.description_text), job.source_url)
        if "visa" not in found and self._hn_headers and candidate.domain:
            for header, url in await self._hn_headers(candidate.domain):
                take("visa", header_visa(header), url)
        if len(found) < 2 and candidate.domain:
            for url, page, is_careers in await self._pages.site_pages(candidate.domain):
                if is_careers:
                    text = html_to_text(page) or ""
                    take("visa", visa_sponsorship(text), url)
                    take("relocation", relocation_support(text), url)
        visa = found.get("visa", (Statement.NOT_STATED, None))
        relocation = found.get("relocation", (Statement.NOT_STATED, None))
        return replace(
            candidate,
            company_visa=visa[0].value,
            company_relocation=relocation[0].value,
            company_evidence_url=visa[1] or relocation[1],
            uk_licensed_sponsor=await self._on_uk_register(candidate),
        )

    async def _on_uk_register(self, candidate: Candidate) -> bool | None:
        postings = [j for j in (candidate.posting, *candidate.alternatives) if j]
        if self._uk_sponsor is None or not any(j.country == "GB" for j in postings):
            return None
        keys: list[str] = []
        for name in (candidate.company_name, (candidate.domain or "").split(".")[0]):
            keys += [k for k in uk_register.name_keys(name or "") if k not in keys]
        return await self._uk_sponsor(keys)

    async def _scan(
        self, ref: BoardRef, search: str | None, roles: tuple[str, ...]
    ) -> BoardScan | None:
        """One scan per board per run, shared by every candidate on it (a
        run searches one set of roles, so the first caller's roles hold)."""
        if ref not in self._scans:
            self._scans[ref] = asyncio.ensure_future(self._scan_one(ref, search, roles))
        return await asyncio.shield(self._scans[ref])

    async def _scan_one(
        self, ref: BoardRef, search: str | None, roles: tuple[str, ...]
    ) -> BoardScan | None:
        # Detail reads (Workday, iCIMS) go to postings for the searched roles
        # only: those are the ones proof reads visa/relocation text from.
        def prefer(title: str) -> bool:
            return relevant_title(title, roles)

        scans = await self._scanner.scan_boards(
            [ref], prefer=prefer if roles else None, search=search
        )
        return scans.get(ref)

    async def _locate_board(
        self, candidate: Candidate, roles: tuple[str, ...]
    ) -> Candidate | RejectReason:
        if candidate.ats_provider and candidate.ats_token:
            return candidate
        careers_pages: list[tuple[str, str, str]] = []
        domains = (
            [candidate.domain]
            if candidate.source is CandidateSource.COMPANY_SITE and candidate.domain
            else await self._name_domains(candidate)
        )
        for domain in domains[:_MAX_DOMAINS_PER_NAME]:
            for url, page, is_careers in await self._pages.site_pages(domain):
                refs = sorted(
                    board_identity.own_board_refs(page, url),
                    key=lambda r: (r.provider.value, r.token),
                )
                if refs:
                    ref = refs[0]
                    return replace(
                        candidate,
                        domain=domain,
                        ats_provider=ref.provider.value,
                        ats_token=ref.token,
                        ats_region=ref.region,
                        resolution=(
                            Resolution.CAREERS_PAGE_LINK if is_careers else Resolution.SITE_LINK
                        ),
                        proof_url=url,
                    )
                if is_careers:
                    careers_pages.append((domain, url, page))
        return await self._from_careers_page(candidate, careers_pages, roles)

    async def _from_careers_page(
        self,
        candidate: Candidate,
        pages: list[tuple[str, str, str]],
        roles: tuple[str, ...],
    ) -> Candidate | RejectReason:
        """No ATS board: the name-matched domain's own careers page listing
        an opening for the role is the proof, and that opening the posting."""
        if self._careers is None:
            return RejectReason.UNPROVEN
        for domain, url, page in pages:
            openings = await self._careers(html_to_text(page) or "", url, roles)
            if openings:
                return replace(
                    candidate,
                    domain=domain,
                    resolution=Resolution.CAREERS_PAGE_POSTING,
                    proof_url=url,
                    posting=openings[0],
                    alternatives=openings[1:_MAX_ALTERNATIVES],
                    role_titles=_titles(candidate, openings[0]),
                )
        return RejectReason.UNPROVEN

    async def _prove_domain(
        self,
        candidate: Candidate,
        ref: BoardRef,
        scan: BoardScan,
        posting: NormalizedJob,
        page_task: asyncio.Future[str | None] | None,
    ) -> Candidate | RejectReason:
        known = await self._known_board(ref.provider.value, ref.token)
        if known:
            _cancel(page_task)
            return replace(candidate, domain=known, resolution=Resolution.KNOWN_BOARD)

        page_url = board_identity.board_page_url(ref, candidate.posting_id)
        page = await page_task if page_task else None
        declared = board_identity.declared_site(ref.provider, page) if page else None
        if declared:
            return replace(
                candidate,
                domain=declared,
                resolution=Resolution.BOARD_SITE_LINK,
                proof_url=page_url,
            )

        # Recruitee publishes a board at the company's own address when it has
        # one ("jobs.acme.com/o/engineer").
        links = tuple(link for job in scan.jobs for link in (job.source_url, *job.links))
        linked = board_identity.posting_link_domains(links, candidate.company_name)
        if linked:
            return replace(
                candidate,
                domain=linked[0],
                resolution=Resolution.POSTING_LINK,
                proof_url=posting.source_url,
            )

        # The site the board is named after is free to try before a paid name
        # search: either way the site has to link this very board.
        guesses = board_identity.likely_sites(ref)
        owned = await self._site_linking(candidate, ref, guesses)
        if owned is None and not candidate.listings:
            found = [d for d in await self._name_domains(candidate) if d not in guesses]
            owned = await self._site_linking(candidate, ref, found[:_MAX_DOMAINS_PER_NAME])
        return owned or RejectReason.UNPROVEN

    async def _site_linking(
        self, candidate: Candidate, ref: BoardRef, domains: Sequence[str]
    ) -> Candidate | None:
        sites = await asyncio.gather(*(self._pages.site_pages(domain) for domain in domains))
        for domain, pages in zip(domains, sites, strict=True):
            for url, html, is_careers in pages:
                if ref in board_identity.own_board_refs(html, url):
                    return replace(
                        candidate,
                        domain=domain,
                        resolution=(
                            Resolution.CAREERS_PAGE_LINK if is_careers else Resolution.SITE_LINK
                        ),
                        proof_url=url,
                    )
        return None

    async def _persist(self, candidate: Candidate, ref: BoardRef, scan: BoardScan) -> None:
        if self._record is None or candidate.domain is None or candidate.resolution is None:
            return
        board = DiscoveredBoard(
            ref=ref,
            source=_PROVEN_SOURCE[candidate.resolution],
            discovered_from_url=candidate.proof_url,
        )
        try:
            await self._record(candidate.domain, board, scan)
        except Exception as exc:  # noqa: BLE001 - the index is a by-product; the match stands
            logger.warning(
                "discovery.index_write_failed",
                extra={"extra_fields": {"error_class": type(exc).__name__}},
            )

    async def _gather(self, coroutines: Iterable[Awaitable[T]]) -> list[T]:
        async def bounded(coroutine: Awaitable[T]) -> T:
            async with self._limit:
                return await coroutine

        return list(await asyncio.gather(*(bounded(c) for c in coroutines)))


def _choose_posting(
    candidate: Candidate, scan: BoardScan, roles: tuple[str, ...], place: PlaceFit
) -> NormalizedJob | RejectReason:
    if candidate.posting_id is not None:
        for job in scan.jobs:
            if job.external_id == candidate.posting_id:
                return job
        # Search results lag the board: the hit's posting is often gone while
        # the company still lists matching roles, so those prove it instead
        # (2026-11-29: 7 of 8 "unreadable" boards, one with 738 postings).
    matching = [job for job in scan.jobs if relevant_title(job.title, roles)]
    if not matching:
        if candidate.posting_id is None:
            return RejectReason.NO_MATCHING_POSTING
        # A listing cut short may have missed the posting.
        return RejectReason.CLOSED if _read_to_the_end(scan) else RejectReason.BOARD_UNREADABLE
    return max(
        matching,
        key=lambda job: choice_order(job, roles, place(job)),
    )


def _closest_role(candidate: Candidate, roles: tuple[str, ...]) -> str | None:
    """The searched role this candidate was found for: what to search its board for."""
    if not roles:
        return None
    return max(roles, key=lambda role: role_closeness(" ".join(candidate.role_titles), (role,)))


def _read_to_the_end(scan: BoardScan) -> bool:
    """The whole listing was read. No provider promises its listing is
    everything, so a full read is still INCOMPLETE for the job index, which
    must never close a job by mistake; here it only words the reason."""
    return (
        scan.outcome is ScanOutcome.COMPLETE
        or scan.reason is ScanReason.UNVERIFIED_PROVIDER_BEHAVIOR
        or scan.reason is ScanReason.EMPTY_LISTING_UNVERIFIED
        # A search of the board that ran out of matches before its limit.
        or (scan.reason is ScanReason.PAGE_LIMIT_REACHED and scan.stats.entries_seen < 60)
    )


_MAX_ALTERNATIVES = 8


def _alternatives(
    scan: BoardScan, roles: tuple[str, ...], chosen: NormalizedJob, place: PlaceFit
) -> list[NormalizedJob]:
    """A board that lists the searched posting often lists the same role in
    other places too (Canonical: "Home based - Worldwide")."""
    others = [
        job
        for job in scan.jobs
        if job.external_id != chosen.external_id and relevant_title(job.title, roles)
    ]
    others.sort(
        key=lambda job: choice_order(job, roles, place(job)),
        reverse=True,
    )
    return others[:_MAX_ALTERNATIVES]


def _titles(candidate: Candidate, posting: NormalizedJob) -> list[str]:
    return [posting.title, *(t for t in candidate.role_titles if t != posting.title)]


def _ref(candidate: Candidate) -> BoardRef:
    return BoardRef(
        provider=JobProvider(candidate.ats_provider or ""),
        token=candidate.ats_token or "",
        region=candidate.ats_region or "global",
    )


def _careers_link(page: str, base_url: str, domain: str) -> str | None:
    """The company's careers page as its home page links it: on the site
    itself or a subdomain of it ("careers.acme.com"). A page about careers
    ("/news/career-tips") is only taken when nothing better is linked."""
    found: list[tuple[int, str]] = []
    for raw in board_identity.page_urls(page):
        try:
            url = urljoin(base_url, raw).split("#")[0]
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
        except ValueError:
            continue
        if host != domain and not host.endswith(f".{domain}"):
            continue
        segments = [s for s in parts.path.lower().split("/") if s]
        if host.split(".")[0] in _CAREERS_HOSTS:
            found.append((0, url))
        elif segments and any(segments[-1].startswith(word) for word in _CAREERS_WORDS):
            found.append((1, url))
        elif any(word in parts.path.lower() for word in _CAREERS_WORDS):
            found.append((2, url))
    return min(found, key=lambda item: item[0])[1] if found else None


def _cancel(task: asyncio.Future[str | None] | None) -> None:
    if task is not None:
        task.cancel()
