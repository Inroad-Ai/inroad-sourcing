"""Sorting web results by code: a company's own team page, an event, a list
of companies, an article about people, or nothing we use."""

from __future__ import annotations

import re
from collections import Counter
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
        # Brokers that copy people's profiles from elsewhere.
        "zoominfo.com",
        "rocketreach.co",
        "apollo.io",
        "signalhire.com",
        "contactout.com",
        "lusha.com",
        "village.ai",
        "bold.pro",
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
        "ashbyhq.com",
        "smartrecruiters.com",
        "myworkdayjobs.com",
        "jobs.nhs.uk",
        "builtin.com",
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
# "jobs.acme.com", "/product-manager-jobs-london", "19 open roles": adverts.
_JOB_HOST = re.compile(r"^(?:jobs?|careers?|job-boards)\.")
_JOB_PATH = re.compile(r"(?<!steve)(?:^|-)jobs?(?:-|$)|^vacancy$|^jobadvert$")
_JOB_TITLE = re.compile(
    r"(?<!steve )\bjobs\b|\bopen roles\b|\bjob (?:advert|opening|description)\b|\bvacancy\b"
    r"|\bwe(?:'re| are) hiring\b",
    re.IGNORECASE,
)
# Sample CVs name people who do not exist.
_RESUME = re.compile(r"\b(?:cvs?|resumes?|résumés?|curriculum vitae)\b|cover letter", re.IGNORECASE)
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
    segments = _segments(url)
    if _on(host, JOB_HOSTS) or _JOB_SEGMENTS & set(segments):
        return True
    if _JOB_HOST.match(host) or any(_JOB_PATH.search(s) for s in segments):
        return True
    if _JOB_TITLE.search(title):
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
    if _RESUME.search(f"{title} {main_label(host).replace('-', ' ')}"):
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


# Pages whose title says they are about someone, with their job.
_ABOUT_SOMEONE = re.compile(
    r"\b(appoint(?:s|ed|ment)?|joins|joined|named|names|promoted|hires|welcomes|interview|"
    r"q&a|in conversation|meet|profile|spotlight|speakers?|our team|the team|staff|committee|"
    r"winners?|awards?|\d+ under \d+|to watch|founders?|founded)\b",
    re.IGNORECASE,
)
_TITLE_WORD = re.compile(r"[^\W_]{3,}")
SAME_STORY = 0.5
MAX_PAGES_PER_HOST = 2


def _role_in(text: str, roles: list[str]) -> bool:
    lowered = text.lower()
    return any(role.lower() in lowered for role in roles)


def promise(hit: Hit, roles: list[str]) -> int:
    """How likely the page names the people wanted, from its title and snippet."""
    return (
        3 * _role_in(hit.title, roles)
        + 2 * bool(_ABOUT_SOMEONE.search(hit.title))
        + _role_in(hit.snippet, roles)
        + bool(_ABOUT_SOMEONE.search(hit.snippet))
        + (hit.kind == "event")
    )


def _same_story(one: set[str], other: set[str]) -> bool:
    return bool(one and other) and len(one & other) / len(one | other) >= SAME_STORY


def _story(hit: Hit) -> set[str]:
    return {w.lower() for w in _TITLE_WORD.findall(hit.title)}


def best_pages(
    hits: list[Hit], roles: list[str], limit: int, taken: list[Hit] | None = None
) -> list[Hit]:
    """The most promising pages, the search's own order breaking ties. The
    same news on several sites is read once, and one site never fills the list.
    `taken` are pages already being read: never given again, and counted in
    both rules."""
    kept: list[Hit] = []
    taken = taken or []
    urls = {hit.url for hit in taken}
    stories = [_story(hit) for hit in taken]
    hosts: Counter[str] = Counter(hit.host for hit in taken)
    for hit in sorted(hits, key=lambda h: -promise(h, roles)):
        if hit.url in urls:
            continue
        story = _story(hit)
        if len(kept) == limit:
            break
        if hosts[hit.host] >= MAX_PAGES_PER_HOST or any(_same_story(story, s) for s in stories):
            continue
        hosts[hit.host] += 1
        stories.append(story)
        kept.append(hit)
    return kept


MAX_COMPANY_WORDS = 5


def _words_of_the_site(title: str, host: str) -> str | None:
    """The words of a headline that spell the site's name: "Asaan Ghar" from
    "Meet the Minds Driving Asaan Ghar Forward" on asaanghar.com."""
    label, words = _squash(main_label(host)), title.split()
    for start in range(len(words)):
        for end in range(start + 1, len(words) + 1):
            if _squash("".join(words[start:end])) == label:
                return " ".join(words[start:end]).strip(" ,.:;'\"()")
    return None


# Pages that list a site's own staff, whatever their title says. "about" and
# "company" often describe somebody else; "people" and "founders" can be a
# magazine's or an investor's.
_OWN_TEAM_SEGMENTS = frozenset(
    {"team", "our-team", "meet-the-team", "staff", "our-staff", "our-people", "leadership",
     "management"}
)  # fmt: skip
# "Our staff", "Meet the team": the page is about the organization named next.
_TEAM_TITLE = re.compile(
    r"^(?:(?:our|the|meet|meet our|meet the)\s+)?(?:\w+\s+)?"
    r"(?:team|staff|people|leadership|management|founders)$",
    re.IGNORECASE,
)
MIN_SITE_NAME_CHARS = 4
MAX_EMPLOYER_CHARS = 80


def own_team_company(hit: Hit, page: str) -> str | None:
    """Who the people of a team page work for, when the page's entry for them
    does not say: the organization its title names ("Our staff - Leeds
    Hospital"), else the site's own name, as the page writes it when it does.
    None for other pages, and when many people share the site."""
    if is_platform_host(hit.host) or not _OWN_TEAM_SEGMENTS & set(_segments(hit.url)):
        return None
    parts = [p.strip() for p in _TITLE_SPLIT.split(hit.title) if p.strip()]
    if (
        len(parts) == 2
        and _TEAM_TITLE.match(parts[0])
        and not _TEAM_TITLE.match(parts[1])
        and len(parts[1]) <= MAX_EMPLOYER_CHARS
        and not parts[1].endswith("...")
    ):
        return parts[1]
    label = main_label(hit.host)
    return _site_name_on(page, _squash(label)) or label.capitalize()


def _site_name_on(page: str, label: str) -> str | None:
    if len(label) < MIN_SITE_NAME_CHARS:
        return None
    words = page.split()
    for start in range(len(words)):
        joined = ""
        for end in range(start, min(start + MAX_COMPANY_WORDS, len(words))):
            joined += _squash(words[end])
            if joined == label:
                return " ".join(words[start : end + 1]).strip(" ,.:;'\"()|\u00a9")
            if not label.startswith(joined):
                break
    return None


def page_key(url: str) -> str:
    """The same page with and without "www." or a closing slash."""
    parts = urlsplit(url)
    return f"{host_of(url)}{parts.path.rstrip('/')}?{parts.query}"


def company_of(hit: Hit) -> FoundCompany:
    """A team page's company: the site's own name from the title, else its host."""
    name = title_company(hit.title) if names_the_site(hit.title, hit.host) else ""
    name = _words_of_the_site(name, hit.host) or name
    if not name or len(name) > 60 or len(name.split()) > MAX_COMPANY_WORDS:
        name = main_label(hit.host).capitalize()
    return FoundCompany(
        domain=hit.host, name=name, source_url=hit.url, why=hit.title[:160] or hit.host
    )
