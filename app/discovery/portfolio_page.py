"""Reading an investor's portfolio page into (company name, website) entries.
Pure: nothing here fetches.

`entries_from_links`: links that leave the investor's site, taken from the
one part of the page that holds most of them. A portfolio grid is that part;
the footer's partner and press links are not, so they are left out.
`entries_from_script`: objects in a script bundle that carry a name and a
website ({name:"Alinia", websiteUrl:"https://alinia.ai"}).

A website is kept as the registrable domain of its link. Platform hosts
(profiles, stores, link shorteners) are never a company's site."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from app.discovery.scope_policy import registrable_domain
from app.signals.identity_match import PLATFORM_DOMAINS
from app.signals.text import collapse, parse_fragment
from app.utils.domain import research_target

MAX_ENTRIES = 2000
# Share of a page's outbound links the portfolio grid must hold.
GRID_SHARE = 0.6
# A status word on at least this share of cards is part of the template.
TEMPLATE_SHARE = 0.8
# A card's text is a name only when it is this short; longer is a blurb.
MAX_NAME_WORDS = 5
# A company the investor marks as sold or closed is not a startup hiring on
# its money ("EXITED", "acq. by Kajabi", "Acquired").
_DONE = re.compile(r"\b(exited|acquired|acq\.? by|ipo'?d|shut ?down|closed|inactive)\b", re.I)
_LINK_TO = re.compile(r"^link to (?P<name>.+?)(?:'s|’s)? website$", re.I)
MAX_NAME_CHARS = 120
# Hosts a portfolio page links that are never one company's site.
_NOT_A_COMPANY = frozenset(
    {
        "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
        "youtube.com", "medium.com", "crunchbase.com", "apple.com", "google.com",
        "play.google.com", "apps.apple.com", "gmpg.org", "w3.org", "webflow.com",
        "wordpress.org", "wordpress.com", "typeform.com", "calendly.com", "substack.com",
        "notion.site", "notion.so", "tiktok.com", "vimeo.com", "spotify.com",
        "bit.ly", "linktr.ee", "hubspot.com", "mailchimp.com", "zohorecruit.com",
    }
)  # fmt: skip
_SCRIPT_OBJECT = re.compile(
    r"name\s*:\s*\"(?P<name>[^\"]{1,120})\"[^{}]{0,400}?"
    r"(?:websiteUrl|website|websiteURL|siteUrl|url|link)\s*:\s*\"(?P<url>https?://[^\"]{4,300})\"",
)


@dataclass(frozen=True)
class PortfolioEntry:
    name: str | None
    url: str
    domain: str


def entries_from_links(html: str, page_url: str) -> list[PortfolioEntry]:
    own = _domain(page_url)
    soup = parse_fragment(html)
    anchors = []
    for anchor in soup.find_all("a", href=True):
        url = urljoin(page_url, str(anchor["href"]).strip())
        domain = _company_domain(url, own)
        if domain is not None:
            anchors.append((anchor, url, domain))
    if not anchors:
        return []
    # The portfolio grid: the deepest container that still holds most of
    # the outbound links (the page body holds all of them, footer included).
    counts: Counter[int] = Counter()
    for anchor, _, _ in anchors:
        for parent in anchor.parents:
            counts[id(parent)] += 1
    needed = math.ceil(len(anchors) * GRID_SHARE)
    grid = max(
        (key for key, count in counts.items() if count >= needed),
        key=lambda key: (_true_depth(key, anchors), -counts[key]),
    )
    grid_ids = {grid}
    in_grid = [
        (anchor, url, domain, _anchor_text(anchor))
        for anchor, url, domain in anchors
        if any(id(parent) in grid_ids for parent in anchor.parents)
    ]
    # A status word on (nearly) every card is the template's hidden filter
    # label, not a status (venturesouq.com: "EXITED" on all 98, 2026-11-14).
    flagged = sum(1 for *_, text in in_grid if _DONE.search(text))
    trust_status = flagged < TEMPLATE_SHARE * len(in_grid)
    entries: dict[str, PortfolioEntry] = {}
    for _, url, domain, text in in_grid:
        if domain not in entries and not (trust_status and _DONE.search(text)):
            entries[domain] = PortfolioEntry(name=_name(text), url=url, domain=domain)
    return list(entries.values())[:MAX_ENTRIES]


def entries_from_script(source: str, page_url: str) -> list[PortfolioEntry]:
    own = _domain(page_url)
    entries: dict[str, PortfolioEntry] = {}
    for match in _SCRIPT_OBJECT.finditer(source):
        domain = _company_domain(match["url"], own)
        if domain is None or domain in entries:
            continue
        name = collapse(match["name"]).strip()[:MAX_NAME_CHARS] or None
        entries[domain] = PortfolioEntry(name=name, url=match["url"], domain=domain)
    return list(entries.values())[:MAX_ENTRIES]


def script_urls(html: str, page_url: str) -> list[str]:
    """The page's own module scripts (same host), where a one-page site
    keeps its data."""
    host = (urlsplit(page_url).hostname or "").lower()
    urls = []
    for tag in parse_fragment(html).find_all("script", src=True):
        url = urljoin(page_url, str(tag["src"]))
        if (urlsplit(url).hostname or "").lower() == host:
            urls.append(url)
    return urls


def _true_depth(key: int, anchors: list) -> int:  # type: ignore[type-arg]
    for anchor, _, _ in anchors:
        for parent in anchor.parents:
            if id(parent) == key:
                return len(list(parent.parents))
    return 0


def _company_domain(url: str, own: str | None) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    domain = research_target(registrable_domain(parts.hostname.lower()))
    if domain is None or domain == own or domain in _NOT_A_COMPANY or domain in PLATFORM_DOMAINS:
        return None
    return domain


def _domain(url: str) -> str | None:
    host = (urlsplit(url).hostname or "").lower()
    return registrable_domain(host) if host else None


def _anchor_text(anchor) -> str:  # type: ignore[no-untyped-def]
    text = collapse(anchor.get_text(" ")).strip()
    if not text:
        image = anchor.find("img")
        text = collapse(str(image.get("alt") or "")).strip() if image else ""
    if not text:
        text = collapse(str(anchor.get("title") or anchor.get("aria-label") or "")).strip()
    return text


def _name(text: str) -> str | None:
    """The card's text when it reads as a name, else None: the company's own
    site names it later."""
    linked = _LINK_TO.match(text)
    if linked:
        text = linked["name"]
    if not text or len(text.split()) > MAX_NAME_WORDS or len(text) > MAX_NAME_CHARS:
        return None
    return text
