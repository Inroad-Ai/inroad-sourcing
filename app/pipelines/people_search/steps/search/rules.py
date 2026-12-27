"""Sorting web results by code: a company's own team page, an event, a list
of companies, an article about people, or nothing we use."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.pipelines.people_search.core.state import Hit
from app.pipelines.people_search.schemas.search import FoundCompany, SourceKind

# Sites we never read people from.
STOP_HOSTS = frozenset(
    {
        "linkedin.com",
        "facebook.com",
        "instagram.com",
        "x.com",
        "twitter.com",
        "youtube.com",
        "wikipedia.org",
        "linktr.ee",
    }
)
EVENT_HOSTS = frozenset({"lu.ma", "sessionize.com", "eventbrite.com", "meetup.com"})
# Job boards and job-site media: they list openings, not a company's own people.
JOB_HOSTS = frozenset(
    {
        "indeed.com",
        "glassdoor.com",
        "ziprecruiter.com",
        "rozee.pk",
        "mediabistro.com",
        "monster.com",
        "naukri.com",
        "jooble.org",
        "lever.co",
        "greenhouse.io",
        "workable.com",
    }
)
# Mentor and speaker directories: they name people without a company, so
# there is no way to an email and the fit is poor. Not read for names.
DIRECTORY_HOSTS = frozenset(
    {
        "adplist.org",
        "mentorcruise.com",
        "topmate.io",
        "clarity.fm",
        "growthmentor.com",
        "intro.co",
        "superpeer.com",
        "codementor.io",
    }
)
# A company's own page about its people: one of these path segments.
TEAM_SEGMENTS = frozenset(
    {"team", "our-team", "leadership", "founders", "people", "management", "about", "about-us",
     "company"}
)  # fmt: skip
_JOB_SEGMENTS = frozenset({"careers", "jobs", "job", "vacancies", "hiring"})
_RECRUITING = re.compile(
    r"\b(recruiting|recruitment|staffing|talent acquisition|job board|vacancies)\b",
    re.IGNORECASE,
)
_TITLE_SPLIT = re.compile(r"\s+[|\-\u2013\u2014:\u00b7]\s+|\s*\|\s*")
_EVENT_WORDS = re.compile(r"\b(speakers?|agenda|lineup|line-up)\b", re.IGNORECASE)
_LIST_TITLE = re.compile(r"^\s*(top|best)\s+\d+\b", re.IGNORECASE)
_PEOPLE_WORDS = re.compile(
    r"\b(interview|profile|meet|founders?|ceo|cto|leaders?|speakers?|people|who|team|about|"
    r"women|men|engineers?|managers?|designers?|researchers?|investors?|organizers?)\b",
    re.IGNORECASE,
)


def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _on(host: str, domains: frozenset[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def is_stop_host(host: str) -> bool:
    return _on(host, STOP_HOSTS)


def is_directory_host(host: str) -> bool:
    return _on(host, DIRECTORY_HOSTS)


def is_platform_host(host: str) -> bool:
    """A site many people share, so its own pages are never one person's."""
    return _on(host, EVENT_HOSTS | DIRECTORY_HOSTS | JOB_HOSTS | STOP_HOSTS)


def _segments(url: str) -> list[str]:
    return [s.lower() for s in urlsplit(url).path.split("/") if s]


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def main_label(host: str) -> str:
    """acme.co.uk -> acme, blog.acme.io -> acme."""
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in {"co", "com", "org", "net", "ac"}:
        parts = parts[:-2]
    else:
        parts = parts[:-1]
    return parts[-1] if parts else host


def title_company(title: str) -> str:
    """The company part of a page title: after the last |, -, : or similar."""
    pieces = [p.strip() for p in _TITLE_SPLIT.split(title or "") if p.strip()]
    return pieces[-1] if pieces else ""


def names_the_site(title: str, host: str) -> bool:
    """The title's company part is the site's own name."""
    part, label = _squash(title_company(title)), _squash(main_label(host))
    if len(part) < 3 or len(label) < 3:
        return False
    return label in part or part in label


def not_a_company(url: str, title: str, snippet: str = "") -> bool:
    """A job board, a careers page, or a recruiter: never a company to meet."""
    host = host_of(url)
    if _on(host, JOB_HOSTS) or _JOB_SEGMENTS & set(_segments(url)):
        return True
    return bool(_RECRUITING.search(f"{title} {snippet}"))


def classify(
    url: str, title: str, snippet: str = "", roles: list[str] | None = None
) -> SourceKind | None:
    """None: a stop-list host, a job board or recruiter, or a page with no sign
    of people. The stage counts job boards and directories before this."""
    host = host_of(url)
    if not host or _on(host, STOP_HOSTS) or not_a_company(url, title, snippet):
        return None
    if _on(host, EVENT_HOSTS) or _EVENT_WORDS.search(title):
        return "event"
    if _LIST_TITLE.search(title):
        return "list"
    if TEAM_SEGMENTS & set(_segments(url)) and names_the_site(title, host):
        return "company_site"
    text = f"{title} {snippet}"
    if _PEOPLE_WORDS.search(text) or any(r.lower() in text.lower() for r in roles or []):
        return "article"
    return None


def company_of(hit: Hit) -> FoundCompany:
    """A team page's company: the site's own name from the title, else its host."""
    name = title_company(hit.title) if names_the_site(hit.title, hit.host) else ""
    if not name or len(name) > 60:
        name = main_label(hit.host).capitalize()
    return FoundCompany(
        domain=hit.host, name=name, source_url=hit.url, why=hit.title[:160] or hit.host
    )
