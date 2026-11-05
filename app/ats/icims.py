"""iCIMS career portals. iCIMS has no public job API (its Search API needs
customer credentials), but every portal serves its listing as plain,
server-rendered HTML - no JavaScript needed. Verified live on 2026-11-05:
  GET https://{portal}.icims.com/jobs/search?pr={page}&in_iframe=1
`in_iframe=1` returns the bare listing without the company's site chrome.
Each job is a card linking /jobs/{id}/{slug}/job, with its title, location
and category; pages are numbered from 0 and a page that has another after
it carries <link rel="next">, so its absence is the end-of-list marker.

The listing has no description. Each job page carries schema.org
JobPosting JSON-LD (description, datePosted, employmentType, the address
country, jobLocationType TELECOMMUTE for remote): the base reads it for a
bounded number of jobs per scan (JobBoardAdapter._read_details). A job not
read this scan is `detail_skipped`, so what an earlier read stored is kept.

Some portals redirect to another iCIMS host (careers-x -> external-x). The
adapter only talks to the portal it was given, so such a redirect fails the
scan (REDIRECT_REJECTED) rather than following it; the company's careers
page links the host that actually serves the listing."""

from __future__ import annotations

import dataclasses
import html
import json
import re
from typing import Any

from app.ats.base import (
    DETAIL_KEY,
    JobBoardAdapter,
    MalformedEntry,
    RawListing,
    ScanAbort,
    ScanContext,
)
from app.ats.detector import ICIMS_HOST_SUFFIX, is_valid_icims_label
from app.ats.normalize import (
    TextBudget,
    build_job,
    coerce_external_id,
    employment_type,
    parse_iso_datetime,
)
from app.domain.job_board import (
    BoardRef,
    JobProvider,
    NormalizedJob,
    ScanReason,
    ScanStats,
    WorkplaceType,
)

# A job link: absolute on the portal's own host, or root-relative.
_JOB_LINK = re.compile(
    r"""<a\b[^>]*?\bhref\s*=\s*["'](?:https?://(?P<host>[a-z0-9.-]+))?"""
    r"""/jobs/(?P<id>\d{1,12})/(?P<slug>[^"'/?#]*)/job(?:[?#][^"']*)?["'][^>]*>""",
    re.I,
)
_CARD_START = re.compile(r"""<li\b[^>]*class\s*=\s*["'][^"']*iCIMS_JobCardItem""", re.I)
_TITLE_ATTR = re.compile(r"""\btitle\s*=\s*["']([^"']*)["']""", re.I)
_HEADING = re.compile(r"<h[1-6]\b[^>]*>(.*?)</h[1-6]>", re.I | re.S)
_LOCATION = re.compile(r"Job Locations?\s*</span>\s*<span\b[^>]*>(.*?)</span>", re.I | re.S)
_CATEGORY = re.compile(
    r"<dt\b[^>]*>\s*(?:Job\s+)?Category\s*</dt>\s*<dd\b[^>]*>(.*?)</dd>", re.I | re.S
)
_NEXT_PAGE = re.compile(r"""<link\b[^>]*\brel\s*=\s*["']next["']""", re.I)
# Any of these says the page is an iCIMS listing, even one with no jobs.
_ICIMS_MARKERS = ("iCIMS_JobsTable", "iCIMS_JobCardItem", "iCIMS_ListingsPage", "iCIMS_MainWrapper")
_JSON_LD = re.compile(
    r"""<script\b[^>]*type\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script>""",
    re.I | re.S,
)
_HTML = ("text/html",)
_TAGS = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")
_TEXT_CHARS = 500


class IcimsAdapter(JobBoardAdapter):
    provider = JobProvider.ICIMS
    reads_details = True

    def allowed_hosts(self, ref: BoardRef) -> frozenset[str]:
        return frozenset({_host(ref)})

    def listing_url(self, ref: BoardRef, *, skip: int = 0, limit: int | None = None) -> str:
        # `skip` is the page number here: iCIMS pages by index, and its page
        # size is the portal's own setting, not ours.
        return f"https://{_host(ref)}/jobs/search?pr={skip}&in_iframe=1"

    async def _collect(self, ref: BoardRef, ctx: ScanContext, stats: ScanStats) -> RawListing:
        host = _host(ref)
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(ctx.policy.max_pages_per_board):
            try:
                text = await self._get_html(self.listing_url(ref, skip=page), ref, ctx, stats)
                cards = parse_listing(text, host)
            except ScanAbort as exc:
                if page == 0:
                    raise  # nothing usable yet: the whole scan failed
                return _listing(entries, interrupted=exc.reason)

            new = [card for card in cards if card["id"] not in seen]
            seen.update(card["id"] for card in cards)
            entries.extend(cards)
            if not _NEXT_PAGE.search(text):
                return _listing(entries, end_proven=True)
            if not new:
                # A "next" page that only repeats what was seen: not a
                # proven end, and paging on would just loop.
                return _listing(entries, end_proven=False)
            if len(entries) > ctx.policy.max_jobs_per_board:
                break
        return _listing(entries, end_proven=False)

    def _entry_id(self, entry: dict[str, Any]) -> str | None:
        return coerce_external_id(entry.get("id"))

    def _to_job(
        self, entry: dict[str, Any], external_id: str, text_budget: TextBudget
    ) -> NormalizedJob:
        detail = entry.get(DETAIL_KEY)
        d: dict[str, Any] = detail if isinstance(detail, dict) else {}
        job = build_job(
            external_id=external_id,
            title=entry.get("title"),
            source_url=entry.get("url"),
            locations=[entry.get("location")],
            workplace=d.get("workplace"),
            department=entry.get("category"),
            employment=d.get("employment"),
            posted_at=d.get("posted_at"),
            description=d.get("description"),
            country=d.get("country") or _leading_country(entry.get("location")),
            text_budget=text_budget,
            link_html=[d.get("description")],
        )
        if job is None:
            raise MalformedEntry
        return job if d else dataclasses.replace(job, detail_skipped=True)

    def _entry_title(self, entry: dict[str, Any]) -> str:
        title = entry.get("title")
        return title if isinstance(title, str) else ""

    def _detail_url(self, ref: BoardRef, entry: dict[str, Any]) -> str | None:
        # entry["url"] was rebuilt from the portal's own host by parse_listing.
        url = entry.get("url")
        return f"{url}?in_iframe=1" if isinstance(url, str) else None

    async def _read_detail(
        self, url: str, ref: BoardRef, ctx: ScanContext, stats: ScanStats
    ) -> dict[str, Any] | None:
        body = await self._request(url, ref, ctx, stats, accept=_HTML)
        posting = job_posting_ld(body.decode("utf-8", errors="replace"))
        if posting is None:
            return None
        return {
            "description": posting.get("description"),
            "posted_at": parse_iso_datetime(posting.get("datePosted")),
            "employment": _employment(posting.get("employmentType")),
            "workplace": (
                WorkplaceType.REMOTE
                if str(posting.get("jobLocationType", "")).upper() == "TELECOMMUTE"
                else None
            ),
            "country": _address_country(posting.get("jobLocation")),
        }


def parse_listing(page: str, host: str) -> list[dict[str, Any]]:
    """The job cards on one listing page, in page order. Raises ScanAbort
    (MALFORMED_RESPONSE) when the page is not an iCIMS listing at all, so a
    login wall or an error page is never read as an empty board."""
    links = []
    linked: set[str] = set()
    for match in _JOB_LINK.finditer(page):
        # A card can link its job twice (title, "apply"): one card per id.
        if (match["host"] or host).lower() == host and match["id"] not in linked:
            linked.add(match["id"])
            links.append(match)
    if not links and not any(marker in page for marker in _ICIMS_MARKERS):
        raise ScanAbort(ScanReason.MALFORMED_RESPONSE)

    starts = [m.start() for m in _CARD_START.finditer(page)]
    cards: list[dict[str, Any]] = []
    for index, link in enumerate(links):
        card = _card_around(page, link.start(), starts, links, index)
        title = _heading(card) or _title_attr(link.group(0), link["id"]) or link["slug"]
        cards.append(
            {
                "id": link["id"],
                # Rebuilt from the portal's own host, never copied from the page.
                "url": f"https://{host}/jobs/{link['id']}/{link['slug']}/job",
                "title": title,
                "location": _first(_LOCATION, card),
                "category": _first(_CATEGORY, card),
            }
        )
    return cards


def job_posting_ld(page: str) -> dict[str, Any] | None:
    """The page's schema.org JobPosting JSON-LD object, or None. Accepts a
    bare object, a list, or an @graph; ignores blocks that fail to parse."""
    for block in _JSON_LD.findall(page):
        try:
            data = json.loads(block)
        except (ValueError, RecursionError):
            continue
        candidates = data if isinstance(data, list) else [data]
        for item in list(candidates):
            if isinstance(item, dict) and isinstance(item.get("@graph"), list):
                candidates = [*candidates, *item["@graph"]]
        for item in candidates:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


def _employment(value: Any) -> Any:
    """schema.org employmentType: "FULL_TIME", or a list of them."""
    values = value if isinstance(value, list) else [value]
    for item in values:
        found = employment_type(item)
        if found is not None:
            return found
    return None


def _address_country(location: Any) -> str | None:
    """jobLocation[].address.addressCountry: a code, or {"name": code}."""
    places = location if isinstance(location, list) else [location]
    for place in places:
        address = place.get("address") if isinstance(place, dict) else None
        country = address.get("addressCountry") if isinstance(address, dict) else None
        if isinstance(country, dict):
            country = country.get("name")
        if isinstance(country, str) and country.strip():
            return country.strip()
    return None


def _card_around(page: str, at: int, starts: list[int], links: list[Any], index: int) -> str:
    """The markup of the card holding the link at `at`: from its card start
    to the next one; without card markup (older templates), from the
    previous job link to the next."""
    if starts:
        begin = max((s for s in starts if s <= at), default=at)
        end = min((s for s in starts if s > at), default=len(page))
        return page[begin:end]
    begin = links[index - 1].end() if index else max(0, at - 2000)
    end = links[index + 1].start() if index + 1 < len(links) else min(len(page), at + 4000)
    return page[begin:end]


def _heading(card: str) -> str | None:
    match = _HEADING.search(card)
    return _text(match.group(1)) if match else None


def _title_attr(anchor: str, job_id: str) -> str | None:
    """`title="23131 - Principal Product Engineer"`: the part after the id."""
    match = _TITLE_ATTR.search(anchor)
    if not match:
        return None
    value = _text(match.group(1)) or ""
    prefix = f"{job_id} - "
    return value[len(prefix) :] if value.startswith(prefix) else value or None


def _first(pattern: re.Pattern[str], card: str) -> str | None:
    match = pattern.search(card)
    return _text(match.group(1)) if match else None


def _text(fragment: str) -> str | None:
    text = _SPACE.sub(" ", html.unescape(_TAGS.sub(" ", fragment))).strip()
    return text[:_TEXT_CHARS] or None


# "US-CA-San Jose": iCIMS portals lead locations with the ISO country code.
_LEADING_COUNTRY = re.compile(r"^([A-Z]{2})-\S")


def _leading_country(value: Any) -> str | None:
    """The leading ISO code; build_job validates it (unknown codes drop)."""
    match = _LEADING_COUNTRY.match(value.strip()) if isinstance(value, str) else None
    return match.group(1) if match else None


def _host(ref: BoardRef) -> str:
    if not is_valid_icims_label(ref.token):
        raise ScanAbort(ScanReason.UNSAFE_URL)
    return f"{ref.token}{ICIMS_HOST_SUFFIX}"


def _listing(
    entries: list[dict[str, Any]],
    *,
    end_proven: bool = False,
    interrupted: ScanReason | None = None,
) -> RawListing:
    return RawListing(
        entries=list(entries), paginated=True, end_proven=end_proven, interrupted=interrupted
    )
