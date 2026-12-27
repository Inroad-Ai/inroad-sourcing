"""Which company an ATS board belongs to, read from pages and data the board
or the company publishes. Pure: it parses what it is handed and fetches
nothing. Used by candidate proof (app/services/candidate_proof.py).

Three readings, each a different kind of evidence:

- `declared_site`: the board's own page names the company's site (Ashby's
  `publicWebsite`, Greenhouse's board logo link, Lever's header logo link).
  Set by whoever owns the ATS account.
- `site_board_refs`: the boards a company page links to or embeds (links,
  iframes, scripts, Lever's `leverJobsOptions` embed).
- `posting_link_domains`: sites a posting's own text links whose name
  matches the board's company. Postings also link partners and products,
  so a link alone is never enough: the name has to match."""

from __future__ import annotations

import html as html_lib
import re
from collections import Counter
from urllib.parse import urljoin, urlsplit

from app.ats.detector import detect_board
from app.discovery.company_candidates import THIRD_PARTY_DOMAINS, name_matches_domain
from app.discovery.scope_policy import registrable_domain
from app.domain.job_board import EU_REGION, BoardRef, JobProvider
from app.utils.domain import research_target

_BOARD_PAGES = {
    JobProvider.ASHBY: "https://jobs.ashbyhq.com/{token}",
    JobProvider.GREENHOUSE: "https://job-boards.greenhouse.io/{token}",
    JobProvider.LEVER: "https://jobs.lever.co/{token}",
}
BOARD_PAGE_HOSTS = frozenset(
    {"jobs.ashbyhq.com", "job-boards.greenhouse.io", "jobs.lever.co", "jobs.eu.lever.co"}
    | {"jobs.smartrecruiters.com"}
)
_ASHBY_SITE = re.compile(r'"publicWebsite"\s*:\s*"([^"]+)"')
_GREENHOUSE_SITE = re.compile(r'"logo"\s*:\s*\{[^{}]*?"href"\s*:\s*"([^"]+)"')
_LEVER_SITE = (
    re.compile(r'<a[^>]+class="[^"]*main-header-logo[^"]*"[^>]+href="([^"]+)"', re.I),
    re.compile(r'<a[^>]+href="([^"]+)"[^>]+class="[^"]*main-header-logo', re.I),
)
# The company's own link in the header of a SmartRecruiters advert.
_SMARTRECRUITERS_SITE = re.compile(r'<a[^>]+href="(https?://[^"]+)"[^>]*class="nav-link"', re.I)
_URL_ATTR = re.compile(r"""(?:href|src|data-src)\s*=\s*["']([^"'<>\s]+)""", re.I)
_LEVER_EMBED = re.compile(r"""leverJobsOptions[^;]*?accountName\s*:\s*["']([\w.-]+)["']""", re.S)
# Careers pages that render a board themselves call the ATS's public API.
_API_BOARDS = (
    (JobProvider.GREENHOUSE, re.compile(r"boards-api\.greenhouse\.io/v1/boards/([\w.-]+)", re.I)),
    (JobProvider.LEVER, re.compile(r"api\.lever\.co/v0/postings/([\w.-]+)", re.I)),
    (JobProvider.ASHBY, re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([\w.-]+)", re.I)),
)
# Board URLs inside a page's script data ("https:\/\/jobs.ashbyhq.com\/Linear\/...")
# rather than in an href: careers pages built on Next.js and similar render them so.
_BOARD_URL_IN_TEXT = re.compile(
    r"https?:(?:\\?/){2}(?:jobs\.ashbyhq\.com|jobs(?:\.eu)?\.lever\.co"
    r"|(?:job-)?boards\.greenhouse\.io)(?:\\?/[\w.-]+)",
    re.I,
)
_MAX_HTML = 3_000_000


def board_page_url(ref: BoardRef, posting_id: str | None = None) -> str | None:
    if ref.provider is JobProvider.SMARTRECRUITERS and posting_id:
        # Its adverts name the company's site; its board page does not.
        return f"https://jobs.smartrecruiters.com/{ref.token}/{posting_id}"
    template = _BOARD_PAGES.get(ref.provider)
    if template is None:
        return None
    url = template.format(token=ref.token)
    if ref.provider is JobProvider.LEVER and ref.region == EU_REGION:
        url = url.replace("jobs.lever.co", "jobs.eu.lever.co")
    return url


def declared_site(provider: JobProvider, page_html: str) -> str | None:
    """The company domain a board page names, or None. A link back to the
    board itself or to another third party is not a company site."""
    text = page_html[:_MAX_HTML]
    patterns = {
        JobProvider.ASHBY: (_ASHBY_SITE,),
        JobProvider.GREENHOUSE: (_GREENHOUSE_SITE,),
        JobProvider.LEVER: _LEVER_SITE,
        JobProvider.SMARTRECRUITERS: (_SMARTRECRUITERS_SITE,),
    }.get(provider, ())
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return company_domain(html_lib.unescape(match.group(1)).replace("\\/", "/"))
    return None


def company_domain(url: str) -> str | None:
    """The registrable domain of a URL when it can be a company's own site."""
    host = (urlsplit(url if "//" in url else f"https://{url}").hostname or "").lower()
    if not host:
        return None
    registrable = registrable_domain(host)
    if registrable in THIRD_PARTY_DOMAINS:
        return None
    return research_target(registrable)


def page_urls(page_html: str) -> list[str]:
    """Raw href/src values, in page order."""
    return [html_lib.unescape(raw) for raw in _URL_ATTR.findall(page_html[:_MAX_HTML])]


def site_board_refs(page_html: str, base_url: str) -> set[BoardRef]:
    """Boards a company page links to or embeds."""
    text = page_html[:_MAX_HTML]
    refs: set[BoardRef] = set()
    for raw in page_urls(text):
        try:
            ref = detect_board(urljoin(base_url, raw))
        except ValueError:
            # A malformed href ("http://[oops") is one bad link, not a bad page.
            continue
        if ref is not None:
            refs.add(ref)
    for match in _BOARD_URL_IN_TEXT.finditer(text):
        ref = detect_board(match.group(0).replace("\\/", "/"))
        if ref is not None:
            refs.add(ref)
    for token in _LEVER_EMBED.findall(text):
        refs.add(BoardRef(provider=JobProvider.LEVER, token=token))
    for provider, pattern in _API_BOARDS:
        refs.update(BoardRef(provider=provider, token=token) for token in pattern.findall(text))
    return refs


# More distinct boards than one company runs: the page lists other companies'
# jobs (customers, portfolio, a jobs aggregator). getcargo.ai/jobs linked 340
# boards on 2026-11-29 and was recorded as owning every one of them.
MAX_OWN_BOARDS_PER_PAGE = 4


def own_board_refs(page_html: str, base_url: str) -> set[BoardRef]:
    """The boards a page can prove belong to its own company: none when it names
    more than MAX_OWN_BOARDS_PER_PAGE."""
    refs = site_board_refs(page_html, base_url)
    return refs if len(refs) <= MAX_OWN_BOARDS_PER_PAGE else set()


# Endings companies write into a board name: "smartlyio" is smartly.io.
_SITE_ENDINGS = ("io", "ai", "app", "tech", "co")


def likely_sites(ref: BoardRef) -> list[str]:
    """Domains a board's name suggests ("newtonx" -> newtonx.com). Guesses to
    check, never proof: the site has to link the board."""
    name = re.sub(r"[^a-z0-9]", "", ref.token.split("/")[0].lower())
    sites = [f"{name}.com"]
    for ending in _SITE_ENDINGS:
        if name.endswith(ending) and len(name) - len(ending) >= 4:
            sites.append(f"{name.removesuffix(ending)}.{ending}")
    return [site for site in sites if len(name) >= 3 and research_target(site)][:2]


def posting_link_domains(links: tuple[str, ...], company_name: str | None) -> list[str]:
    """Domains a posting links that match the company's name, most-linked
    first."""
    if not company_name:
        return []
    counts: Counter[str] = Counter()
    for link in links:
        domain = company_domain(link)
        if domain and name_matches_domain(company_name, domain):
            counts[domain] += 1
    return [domain for domain, _ in counts.most_common()]
