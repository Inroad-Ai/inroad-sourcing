"""Free job feeds: employers hiring now, one lead per employer. Pure: builds
requests and parses bodies.

Every source here was checked live on 2026-12-12 (robots.txt allows the
feed URL; no key needed). Job texts are never kept: only the employer, a few
job titles and the job URL, which most feeds ask to keep for attribution.
A `domain` is set only when the feed itself gives the employer's website
(JobTech, We Work Remotely). RSS/Atom is parsed with defusedxml (no entity
expansion, no external entities); the body is size-bounded by SafeFetcher.

Not built: Authentic Jobs (its /feed/ is blog posts, not jobs) and Jobspresso
(its job feed needs a query URL, which robots.txt disallows with `/*?`)."""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from datetime import date
from typing import Any
from xml.etree.ElementTree import Element

import defusedxml.ElementTree as safe_et

from app.discovery.open_sources._common import load_json, name_key, site, text
from app.domain.api_quota import QuotaRule
from app.domain.open_sources import OpenSource, OpenSourceParseError, Page, ParsedPage
from app.domain.register_discovery import RegisterEntry, RegisterSource

MAX_JOBS_PER_LEAD = 10


def _entries(
    jobs: Iterable[dict[str, Any]],
    *,
    source: str,
    hint: str,
    attribution: str,
    country: str = "",
) -> list[RegisterEntry]:
    """Groups job dicts (`company`, optional `domain`, `region`, rest kept)
    into one lead per employer."""
    leads: dict[str, dict[str, Any]] = {}
    for job in jobs:
        name = text(job.pop("company", ""))
        if not name or len(name) > 150:
            continue
        domain, region = job.pop("domain", None), job.pop("region", None)
        lead = leads.setdefault(
            name_key(name), {"name": name, "domain": None, "region": None, "jobs": []}
        )
        lead["domain"] = lead["domain"] or domain
        lead["region"] = lead["region"] or region
        lead["jobs"].append({k: v for k, v in job.items() if v})
    return [
        RegisterEntry(
            source=source,
            external_id=key,
            company_name=lead["name"],
            country=country,
            region=lead["region"],
            industry_hint=hint,
            raw_data={"jobs": lead["jobs"][:MAX_JOBS_PER_LEAD], "attribution": attribution},
            domain=lead["domain"],
        )
        for key, lead in leads.items()
    ]


def _xml_items(body: bytes, what: str) -> list[Element]:
    try:
        root = safe_et.fromstring(body)
    except Exception as exc:  # noqa: BLE001 - ParseError or a defusedxml refusal
        raise OpenSourceParseError(f"unexpected {what} feed") from exc
    items = [el for el in root.iter() if el.tag.rsplit("}", 1)[-1] in ("item", "entry")]
    if not items and root.tag.rsplit("}", 1)[-1] not in ("rss", "feed", "channel"):
        raise OpenSourceParseError(f"unexpected {what} feed")
    return items


def _child(item: Element, name: str) -> str:
    for el in item:
        if el.tag.rsplit("}", 1)[-1] == name:
            return text(el.text)
    return ""


def _link(item: Element) -> str:
    for el in item:
        if el.tag.rsplit("}", 1)[-1] == "link":
            return text(el.get("href") or el.text)
    return ""


# ---------------------------------------------------------------- Sweden JobTech
# Arbetsförmedlingen's open JobSearch API (jobtechdev.se), no key. Each ad
# names the employer, its website and its organisation number. Up to 2,000
# ads per query (offset + limit); ~2,300 new ads a day, newest first.
JOBTECH_HOST = "jobsearch.api.jobtechdev.se"
JOBTECH_PAGE = 100
JOBTECH_PAGES = 20


def jobtech_pages(today: date) -> list[Page]:
    return [
        Page(
            url=f"https://{JOBTECH_HOST}/search?published-after=1440&sort=pubdate-desc"
            f"&limit={JOBTECH_PAGE}&offset={i * JOBTECH_PAGE}",
            query="day",
            page_size=JOBTECH_PAGE,
        )
        for i in range(JOBTECH_PAGES)
    ]


def jobtech_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "JobTech")
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        raise OpenSourceParseError("unexpected JobTech body")
    jobs = []
    for hit in data["hits"]:
        employer = (hit or {}).get("employer") or {}
        address = hit.get("workplace_address") or {}
        jobs.append(
            {
                "company": employer.get("name"),
                "domain": site(employer.get("url")),
                "region": text(address.get("municipality")) or None,
                "title": text(hit.get("headline")),
                "org_number": employer.get("organization_number"),
                "url": hit.get("webpage_url"),
            }
        )
    entries = _entries(
        jobs,
        source=RegisterSource.JOBTECH_SE,
        hint="hiring in Sweden (Arbetsförmedlingen)",
        attribution="Arbetsförmedlingen JobTech (jobtechdev.se)",
        country="SE",
    )
    return ParsedPage(entries, len(data["hits"]))


JOBTECH_SE = OpenSource(
    source=RegisterSource.JOBTECH_SE,
    host=JOBTECH_HOST,
    licence="JobTech Dev open data (CC0)",
    pages=jobtech_pages,
    parse=jobtech_parse,
    quotas=(QuotaRule(100, "day"),),
)

# ---------------------------------------------------------------- We Work Remotely
# The public RSS feed (100 newest jobs). Titles read "Company: Job title";
# the description starts with the employer's headquarters and website.
WWR_HOST = "weworkremotely.com"
_WWR_URL = re.compile(r"<strong>URL:</strong>\s*<a href=\"([^\"]+)\"")
_WWR_HQ = re.compile(r"<strong>Headquarters:</strong>\s*([^<]+)")


def wwr_pages(today: date) -> list[Page]:
    return [Page(url=f"https://{WWR_HOST}/remote-jobs.rss")]


def wwr_parse(body: bytes, today: date) -> ParsedPage:
    items = _xml_items(body, "We Work Remotely")
    jobs = []
    for item in items:
        company, _, title = _child(item, "title").partition(": ")
        description = html.unescape(_child(item, "description"))
        url, hq = _WWR_URL.search(description), _WWR_HQ.search(description)
        jobs.append(
            {
                "company": company if title else "",
                "domain": site(url.group(1)) if url else None,
                "region": text(hq.group(1)) if hq else None,
                "title": text(title),
                "category": _child(item, "category"),
                "url": _link(item),
            }
        )
    entries = _entries(
        jobs,
        source=RegisterSource.WEWORKREMOTELY,
        hint="hiring remotely (We Work Remotely)",
        attribution="We Work Remotely (weworkremotely.com)",
    )
    return ParsedPage(entries, len(items))


WEWORKREMOTELY = OpenSource(
    source=RegisterSource.WEWORKREMOTELY,
    host=WWR_HOST,
    licence="public RSS feed (link back to the job)",
    pages=wwr_pages,
    parse=wwr_parse,
    quotas=(QuotaRule(24, "day"),),
)

# ---------------------------------------------------------------- Himalayas
# himalayas.app/jobs/api, no key, 20 jobs a request, newest first. Offset
# paging still works (cursor is preferred; the runner pages by URL).
HIMALAYAS_HOST = "himalayas.app"
HIMALAYAS_PAGE = 20
HIMALAYAS_PAGES = 25


def himalayas_pages(today: date) -> list[Page]:
    return [
        Page(
            url=f"https://{HIMALAYAS_HOST}/jobs/api?limit={HIMALAYAS_PAGE}"
            f"&offset={i * HIMALAYAS_PAGE}",
            query="newest",
            page_size=HIMALAYAS_PAGE,
        )
        for i in range(HIMALAYAS_PAGES)
    ]


def himalayas_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "Himalayas")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise OpenSourceParseError("unexpected Himalayas body")
    jobs = [
        {
            "company": (job or {}).get("companyName"),
            "title": text(job.get("title")),
            "slug": job.get("companySlug"),
            "locations": (job.get("locationRestrictions") or [])[:5],
            "url": job.get("guid"),
        }
        for job in data["jobs"]
    ]
    entries = _entries(
        jobs,
        source=RegisterSource.HIMALAYAS,
        hint="hiring remotely (Himalayas)",
        attribution="Himalayas (himalayas.app)",
    )
    return ParsedPage(entries, len(data["jobs"]))


HIMALAYAS = OpenSource(
    source=RegisterSource.HIMALAYAS,
    host=HIMALAYAS_HOST,
    licence="Himalayas public jobs API (link back to the job)",
    pages=himalayas_pages,
    parse=himalayas_parse,
    quotas=(QuotaRule(100, "day"),),
)

# ---------------------------------------------------------------- Jobicy
# jobicy.com/api/jobs, no key. Its notice: credit Jobicy with a direct link
# and send applicants to the original job URL. The job URL is kept.
JOBICY_HOST = "jobicy.com"


def jobicy_pages(today: date) -> list[Page]:
    return [Page(url=f"https://{JOBICY_HOST}/api/jobs?count=100")]


def jobicy_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "Jobicy")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise OpenSourceParseError("unexpected Jobicy body")
    jobs = [
        {
            "company": (job or {}).get("companyName"),
            "title": text(job.get("jobTitle")),
            "geo": job.get("jobGeo"),
            "industry": (job.get("jobIndustry") or [])[:3],
            "url": job.get("url"),
        }
        for job in data["jobs"]
    ]
    entries = _entries(
        jobs,
        source=RegisterSource.JOBICY,
        hint="hiring remotely (Jobicy)",
        attribution="Jobicy (jobicy.com)",
    )
    return ParsedPage(entries, len(data["jobs"]))


JOBICY = OpenSource(
    source=RegisterSource.JOBICY,
    host=JOBICY_HOST,
    licence="Jobicy API (credit Jobicy with a direct link)",
    pages=jobicy_pages,
    parse=jobicy_parse,
    quotas=(QuotaRule(24, "day"),),
)

# ---------------------------------------------------------------- Working Nomads
WORKINGNOMADS_HOST = "www.workingnomads.com"


def workingnomads_pages(today: date) -> list[Page]:
    return [Page(url=f"https://{WORKINGNOMADS_HOST}/api/exposed_jobs/")]


def workingnomads_parse(body: bytes, today: date) -> ParsedPage:
    data = load_json(body, "Working Nomads")
    if not isinstance(data, list):
        raise OpenSourceParseError("unexpected Working Nomads body")
    jobs = [
        {
            "company": (job or {}).get("company_name"),
            "title": text(job.get("title")),
            "category": job.get("category_name"),
            "url": job.get("url"),
        }
        for job in data
        if isinstance(job, dict)
    ]
    entries = _entries(
        jobs,
        source=RegisterSource.WORKINGNOMADS,
        hint="hiring remotely (Working Nomads)",
        attribution="Working Nomads (workingnomads.com)",
    )
    return ParsedPage(entries, len(data))


WORKINGNOMADS = OpenSource(
    source=RegisterSource.WORKINGNOMADS,
    host=WORKINGNOMADS_HOST,
    licence="Working Nomads public jobs feed (link back to the job)",
    pages=workingnomads_pages,
    parse=workingnomads_parse,
    quotas=(QuotaRule(24, "day"),),
)

# ---------------------------------------------------------------- MyJobMag (Nigeria)
# The public XML feed (100 newest). Only items titled "Jobs at <Employer>"
# name the employer; the rest ("Customer Service at ...") are skipped.
MYJOBMAG_HOST = "www.myjobmag.com"
_MYJOBMAG_TITLE = re.compile(r"^(?:Latest\s+)?Jobs at\s+(.+)$", re.IGNORECASE)


def myjobmag_pages(today: date) -> list[Page]:
    return [Page(url=f"https://{MYJOBMAG_HOST}/jobsxml.xml")]


def myjobmag_parse(body: bytes, today: date) -> ParsedPage:
    items = _xml_items(body, "MyJobMag")
    jobs = []
    for item in items:
        match = _MYJOBMAG_TITLE.match(_child(item, "title"))
        jobs.append(
            {
                "company": match.group(1).strip() if match else "",
                "industry": _child(item, "industry"),
                "url": _link(item),
            }
        )
    entries = _entries(
        jobs,
        source=RegisterSource.MYJOBMAG,
        hint="hiring in Nigeria (MyJobMag)",
        attribution="MyJobMag (myjobmag.com)",
        country="NG",
    )
    return ParsedPage(entries, len(items))


MYJOBMAG = OpenSource(
    source=RegisterSource.MYJOBMAG,
    host=MYJOBMAG_HOST,
    licence="public XML feed (link back to the job)",
    pages=myjobmag_pages,
    parse=myjobmag_parse,
    quotas=(QuotaRule(24, "day"),),
)

# ---------------------------------------------------------------- NoDesk
# The public RSS feed (10 newest). Titles read "Job title at Company".
NODESK_HOST = "nodesk.co"


def nodesk_pages(today: date) -> list[Page]:
    return [Page(url=f"https://{NODESK_HOST}/remote-jobs/index.xml")]


def nodesk_parse(body: bytes, today: date) -> ParsedPage:
    items = _xml_items(body, "NoDesk")
    jobs = []
    for item in items:
        title, sep, company = _child(item, "title").rpartition(" at ")
        jobs.append({"company": company if sep else "", "title": title, "url": _link(item)})
    entries = _entries(
        jobs,
        source=RegisterSource.NODESK,
        hint="hiring remotely (NoDesk)",
        attribution="NoDesk (nodesk.co)",
    )
    return ParsedPage(entries, len(items))


NODESK = OpenSource(
    source=RegisterSource.NODESK,
    host=NODESK_HOST,
    licence="public RSS feed (link back to the job)",
    pages=nodesk_pages,
    parse=nodesk_parse,
    quotas=(QuotaRule(24, "day"),),
)

# ---------------------------------------------------------------- Landing.jobs
# The public Atom feed (tech jobs, mostly Portugal and remote). Its XML is not
# well-formed (it uses an undeclared `lj:` prefix), so entries are read with
# fixed patterns, never an XML parser that could be tricked. The employer is
# the entry's <author><name>.
LANDINGJOBS_HOST = "landing.jobs"
_LJ_ENTRY = re.compile(r"<entry>(.*?)</entry>", re.S)


def _lj_field(entry: str, tag: str) -> str:
    match = re.search(rf"<{tag}>(.*?)</{tag}>", entry, re.S)
    return text(html.unescape(match.group(1))) if match else ""


def landingjobs_pages(today: date) -> list[Page]:
    return [Page(url=f"https://{LANDINGJOBS_HOST}/feed")]


def landingjobs_parse(body: bytes, today: date) -> ParsedPage:
    content = body.decode("utf-8", errors="replace")
    if "<feed" not in content[:500]:
        raise OpenSourceParseError("unexpected Landing.jobs feed")
    entries_xml = _LJ_ENTRY.findall(content)
    jobs = []
    for entry in entries_xml:
        author = re.search(r"<author>(.*?)</author>", entry, re.S)
        city, country = _lj_field(entry, "lj:city"), _lj_field(entry, "lj:country")
        jobs.append(
            {
                "company": _lj_field(author.group(1), "name") if author else "",
                # The feed writes "false" for a job with no city (remote).
                "region": ", ".join(x for x in (city, country) if x and x != "false") or None,
                "title": _lj_field(entry, "title"),
                "contract": _lj_field(entry, "lj:job_type"),
                "url": _lj_field(entry, "id"),
            }
        )
    entries = _entries(
        jobs,
        source=RegisterSource.LANDINGJOBS,
        hint="hiring in tech (Landing.jobs)",
        attribution="Landing.jobs (landing.jobs)",
    )
    return ParsedPage(entries, len(entries_xml))


LANDINGJOBS = OpenSource(
    source=RegisterSource.LANDINGJOBS,
    host=LANDINGJOBS_HOST,
    licence="public Atom feed (link back to the job)",
    pages=landingjobs_pages,
    parse=landingjobs_parse,
    quotas=(QuotaRule(24, "day"),),
)

JOB_FEEDS = (
    JOBTECH_SE,
    WEWORKREMOTELY,
    HIMALAYAS,
    JOBICY,
    WORKINGNOMADS,
    MYJOBMAG,
    NODESK,
    LANDINGJOBS,
)
