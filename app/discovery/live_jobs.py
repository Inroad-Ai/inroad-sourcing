"""Free live job searches that name the employer's own website. Pure: builds
request URLs and parses bodies.

- Workable's public job search (jobs.workable.com): every company hiring on
  Workable, any field, searched by role and place. Each posting carries the
  website its company set on its own Workable account.
- NHS Jobs' public vacancy search (jobs.nhs.uk), offered for other sites to
  reuse. The listing names the employer; the advert page links its website.
- Himalayas' public jobs API (himalayas.app/api): remote jobs by the country
  they are open to. It names the employer but not its website, so each job
  still has to be found on the employer's own board. Its terms: show its own
  link for the job, unchanged, name Himalayas, and pass the jobs to no other
  site.

No key for any. Checked live on 2026-12-27; robots.txt allows all three."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlsplit

import defusedxml.ElementTree as safe_et

from app.ats.normalize import build_job, html_to_text, parse_iso_datetime
from app.discovery.board_identity import company_domain
from app.discovery.company_candidates import choice_order, out_of_reach, place_fit, relevant_title
from app.domain.company_discovery import DiscoveryRequest
from app.domain.job_board import NormalizedJob, WorkplaceType
from app.utils.countries import country_code

WORKABLE_HOST = "jobs.workable.com"
NHS_HOST = "www.jobs.nhs.uk"
NHS_ADVERT_HOST = "beta.jobs.nhs.uk"
HIMALAYAS_HOST = "himalayas.app"
MAX_WORKABLE_SEARCHES = 6
# Its answers hold 20 jobs; the next 20 are read for the first searches only.
MAX_WORKABLE_SECOND_PAGES = 3
MAX_NHS_ROLES = 3
_NHS_PAGES = (1, 2)  # 10 jobs each
MAX_HIMALAYAS_ROLES = 3
_HIMALAYAS_PAGES = (1, 2)  # 20 jobs each

_WORKPLACES = {
    "remote": WorkplaceType.REMOTE,
    "hybrid": WorkplaceType.HYBRID,
    "on_site": WorkplaceType.ONSITE,
}
_NHS_SITE = re.compile(r'<a[^>]+href="([^"]+)"[^>]*id="employer_website_url_link"', re.I)
_NHS_TEXT_START = re.compile(r"\bJob summary\b", re.I)


@dataclass(frozen=True)
class LiveJob:
    job: NormalizedJob
    company: str
    # None when the listing does not give it (NHS Jobs: on the advert page).
    # None too when only the employer's own board can show it (Himalayas).
    domain: str | None
    # The site's own short name for the employer (Himalayas).
    slug: str | None = None


class LiveJobsParseError(ValueError):
    pass


def workable_urls(request: DiscoveryRequest) -> list[str]:
    """One search per (place, role): every role is tried in the best place
    before any role is tried in the next one."""
    urls: list[str] = []
    for place in _places(request):
        for role in request.roles:
            url = f"https://{WORKABLE_HOST}/api/v1/jobs?{urlencode({'query': role, **place})}"
            if url not in urls:
                urls.append(url)
    return urls[:MAX_WORKABLE_SEARCHES]


def _places(request: DiscoveryRequest) -> list[dict[str, str]]:
    places: list[dict[str, str]] = []
    country = request.locations[-1] if request.locations else None
    if request.onsite or (request.locations and not request.remote and not request.relocation):
        if len(request.locations) > 1:
            places.append({"location": ", ".join(request.locations)})
        if country:
            places.append({"location": country})
    if request.remote:
        # Every remote job there is filed under the country it is open to (160
        # of 160 on 2026-12-27), so a search naming none only brings jobs in
        # other countries: for someone whose country is not known.
        if country and country_code(country):
            places.append({"workplace": "remote", "location": country})
        else:
            places.append({"workplace": "remote"})
    if request.relocation:
        places += [{"location": place} for place in request.relocation_places] or [{}]
    return places or [{}]


def nhs_urls(request: DiscoveryRequest) -> list[str]:
    """Only for someone looking to work in the UK: at home there, or moving."""
    home = country_code(request.locations[-1]) if request.locations else None
    at_home = home == "GB" and (request.onsite or not (request.remote or request.relocation))
    moving = request.relocation and (
        not request.relocation_places
        or any(country_code(p) == "GB" or p == "Europe" for p in request.relocation_places)
    )
    if not (at_home or moving):
        return []
    city = request.locations[0] if at_home and len(request.locations) > 1 else None
    return [
        f"https://{NHS_HOST}/api/v1/search_xml?"
        + urlencode({"keyword": role, **({"location": city} if city else {}), "page": page})
        for page in _NHS_PAGES
        for role in request.roles[:MAX_NHS_ROLES]
    ]


def himalayas_urls(request: DiscoveryRequest) -> list[str]:
    """Remote jobs only. `country` also brings the jobs open worldwide."""
    if not request.remote:
        return []
    home = country_code(request.locations[-1]) if request.locations else None
    place = {"country": home} if home else {"worldwide": "true"}
    return [
        f"https://{HIMALAYAS_HOST}/jobs/api/search?{urlencode({'q': role, **place, 'page': page})}"
        for page in _HIMALAYAS_PAGES
        for role in request.roles[:MAX_HIMALAYAS_ROLES]
    ]


def parse_himalayas(body: bytes, *, home: str | None = None) -> list[LiveJob]:
    """`home`: the country searched for, kept first among the many a job may
    be open to."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise LiveJobsParseError("unexpected Himalayas body") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        raise LiveJobsParseError("unexpected Himalayas body")
    return [found for raw in payload["jobs"] if (found := _himalayas_job(raw, home)) is not None]


def _himalayas_job(raw: Any, home: str | None) -> LiveJob | None:
    if not isinstance(raw, dict):
        return None
    company, slug, url = (raw.get(k) for k in ("companyName", "companySlug", "applicationLink"))
    if not (isinstance(company, str) and isinstance(slug, str) and isinstance(url, str)):
        return None
    if not (company.strip() and slug):
        return None
    if urlsplit(url).hostname != HIMALAYAS_HOST:
        return None
    expires = _moment(raw.get("expiryDate"))
    if expires is not None and expires <= datetime.now(UTC):
        return None
    given = raw.get("locationRestrictions")
    countries = [c for c in given if isinstance(c, str)] if isinstance(given, list) else []
    countries.sort(key=lambda name: home is None or country_code(name) != home)
    job = build_job(
        external_id=str(raw.get("guid") or url),
        title=raw.get("title"),
        source_url=url,
        locations=countries or ["Worldwide"],
        workplace=WorkplaceType.REMOTE,
        posted_at=_moment(raw.get("pubDate")),
        description=raw.get("description"),
    )
    return LiveJob(job, company.strip(), None, slug) if job else None


def _moment(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(value, UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def parse_workable(body: bytes) -> list[LiveJob]:
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise LiveJobsParseError("unexpected Workable body") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        raise LiveJobsParseError("unexpected Workable body")
    return [found for raw in payload["jobs"] if (found := _workable_job(raw)) is not None]


def workable_next_page(url: str, body: bytes) -> str | None:
    """The search after `url`'s answer `body`, when it has more jobs."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return None
    token = payload.get("nextPageToken") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        return None
    return f"{url}&{urlencode({'pageToken': token})}"


def _workable_job(raw: Any) -> LiveJob | None:
    if not isinstance(raw, dict) or raw.get("state") != "published":
        return None
    company = raw.get("company")
    if not isinstance(company, dict) or not isinstance(company.get("title"), str):
        return None
    website = company.get("website")
    domain = company_domain(website) if isinstance(website, str) and website else None
    if domain is None:
        return None
    given = raw.get("location")
    location: dict[str, Any] = given if isinstance(given, dict) else {}
    parts = [location.get(key) for key in ("city", "subregion", "countryName")]
    joined = ", ".join(p for p in parts if isinstance(p, str) and p)
    text = [raw.get(key) for key in ("description", "requirementsSection", "benefitsSection")]
    job = build_job(
        external_id=str(raw.get("id") or ""),
        title=raw.get("title"),
        source_url=raw.get("url"),
        locations=[joined] if joined else [],
        country=location.get("countryName"),
        workplace=_WORKPLACES.get(str(raw.get("workplace"))),
        posted_at=parse_iso_datetime(raw.get("created")),
        description="\n".join(t for t in text if isinstance(t, str) and t) or None,
    )
    return LiveJob(job, company["title"].strip(), domain) if job else None


def parse_nhs(body: bytes) -> list[LiveJob]:
    try:
        root = safe_et.fromstring(body)
    except Exception as exc:  # noqa: BLE001 - ParseError or a defusedxml refusal
        raise LiveJobsParseError("unexpected NHS Jobs body") from exc
    if root.tag != "nhsJobs":
        raise LiveJobsParseError("unexpected NHS Jobs body")
    found: list[LiveJob] = []
    for item in root.iter("vacancyDetails"):
        employer = (item.findtext("employer") or "").strip()
        url = item.findtext("url") or ""
        job = build_job(
            external_id=item.findtext("reference") or item.findtext("id") or "",
            title=item.findtext("title"),
            source_url=url,
            locations=[loc.text for loc in item.iter("location") if loc.text],
            country="GB",
            posted_at=parse_iso_datetime(item.findtext("postDate")),
            description=item.findtext("description"),
        )
        if job and employer and urlsplit(url).hostname == NHS_ADVERT_HOST:
            found.append(LiveJob(job, employer, None))
    return found


def with_nhs_advert(found: LiveJob, page: str) -> LiveJob | None:
    """The advert's full text and the employer's website it links; None when
    it links none."""
    match = _NHS_SITE.search(page)
    domain = company_domain(match.group(1)) if match else None
    if domain is None:
        return None
    text = html_to_text(page) or ""
    start = _NHS_TEXT_START.search(text)
    text = text[start.start() :] if start else text
    return replace(found, domain=domain, job=replace(found.job, description_text=text or None))


def closest(jobs: Iterable[LiveJob], request: DiscoveryRequest) -> list[LiveJob]:
    """The jobs for a searched role that the person could take, each once, the
    best first (choice_order)."""
    unique = {found.job.source_url: found for found in jobs}
    kept = [
        found
        for found in unique.values()
        if relevant_title(found.job.title, request.roles) and not out_of_reach(found.job, request)
    ]
    kept.sort(
        key=lambda found: choice_order(found.job, request.roles, place_fit(found.job, request)),
        reverse=True,
    )
    return kept
