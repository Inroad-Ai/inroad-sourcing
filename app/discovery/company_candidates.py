"""Company discovery parsing: search queries from a structured request,
candidate companies from search hits, and the name <-> domain check that
keeps a name search from resolving to a namesake. Pure: no network, no
database. Precision over recall - a hit whose employer cannot be read off
its URL or title is rejected, never guessed.

Three kinds of hit become candidates:

- ATS postings (boards.greenhouse.io/<token>/..., jobs.lever.co/<token>/...,
  jobs.ashbyhq.com/<token>/...): the employer is the board.
- Third-party job boards whose titles name the employer in a known pattern
  ("Acme hiring Backend Engineer in Berlin | LinkedIn").
- A careers/jobs path on a host that is not a known third party: taken to
  be the company's own site.

Anything else - articles, aggregator pages, social posts - is ignored."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.discovery.scope_policy import registrable_domain
from app.domain.company_discovery import (
    Candidate,
    CandidateSource,
    DiscoveryRequest,
    HitEvidence,
    RejectReason,
)
from app.domain.olostep import SearchHit
from app.utils.domain import research_target

_ATS_HOSTS = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
}
_ATS_QUERY = (
    "(site:boards.greenhouse.io OR site:job-boards.greenhouse.io"
    " OR site:jobs.lever.co OR site:jobs.ashbyhq.com)"
)

# Registrable domains that are never a hiring company's own site in this
# context: job boards, social networks, aggregators, ATS and search hosts.
THIRD_PARTY_DOMAINS = frozenset(
    {
        "indeed.com",
        "linkedin.com",
        "glassdoor.com",
        "ziprecruiter.com",
        "monster.com",
        "wellfound.com",
        "angel.co",
        "workatastartup.com",
        "ycombinator.com",
        "builtin.com",
        "dice.com",
        "simplyhired.com",
        "careerbuilder.com",
        "remoteok.com",
        "weworkremotely.com",
        "remote.co",
        "flexjobs.com",
        "otta.com",
        "welcometothejungle.com",
        "himalayas.app",
        "jobgether.com",
        "talent.com",
        "jooble.org",
        "adzuna.com",
        "jobrapido.com",
        "bebee.com",
        "facebook.com",
        "twitter.com",
        "x.com",
        "instagram.com",
        "youtube.com",
        "tiktok.com",
        "reddit.com",
        "quora.com",
        "medium.com",
        "substack.com",
        "github.com",
        "google.com",
        "crunchbase.com",
        "wikipedia.org",
        "bloomberg.com",
        "techcrunch.com",
        "forbes.com",
        "greenhouse.io",
        "lever.co",
        "ashbyhq.com",
        "workable.com",
        "bamboohr.com",
        "breezy.hr",
        "smartrecruiters.com",
        "jobvite.com",
        "myworkdayjobs.com",
        "icims.com",
        "taleo.net",
        "recruitee.com",
        "teamtailor.com",
        "personio.de",
        "personio.com",
        "works-hub.com",
        "workday.com",
        "successfactors.com",
        "jazzhr.com",
        "applytojob.com",
        "rippling.com",
    }
)
_CAREERS_SEGMENTS = frozenset(
    {
        "careers",
        "career",
        "jobs",
        "job",
        "join",
        "join-us",
        "joinus",
        "work-with-us",
        "openings",
        "open-positions",
        "positions",
        "vacancies",
        "hiring",
    }
)
_LINKEDIN = re.compile(
    r"^(?P<company>.+?) hiring (?P<role>.+?)(?: in [^|]+)?\s*\|\s*LinkedIn", re.I
)
_INDEED = re.compile(r"^(?P<role>.+?) - (?P<company>[^-|]+?) - [^|]+\|\s*Indeed", re.I)
_ROLE_AT = re.compile(
    r"^(?:job application for )?(?P<role>.+?) (?:at|@) (?P<company>[^|•\-–]+)", re.I
)
_LEVER = re.compile(r"^(?P<company>[^-–|]+?)\s+[-–]\s+(?P<role>.+)$")
_NAME_NOISE = frozenset(
    {
        "inc",
        "llc",
        "ltd",
        "limited",
        "corp",
        "corporation",
        "co",
        "company",
        "gmbh",
        "ag",
        "sa",
        "bv",
        "plc",
        "the",
        "group",
        "holdings",
        "technologies",
        "technology",
        "labs",
        "hq",
        "software",
        "systems",
        "careers",
        "jobs",
    }
)
_MAX_FIELD = 120


def build_queries(request: DiscoveryRequest, *, limit: int) -> list[str]:
    """One ATS-restricted query per role: board postings name the employer
    in their URL, so they resolve without guessing. Deterministic, so equal
    requests share the search cache.

    Each query takes the next skills in turn, so four queries cover up to
    eight skills instead of repeating the first two. A place-only query (a
    city, not remote) carries one skill: city plus two skills on three ATS
    hosts found nothing in the 2026-10-31 baseline."""
    place = (
        "remote" if request.remote and not request.locations else " ".join(request.locations[:1])
    )
    if request.remote and request.locations:
        place = f"({request.locations[0]} OR remote)"
    per_query = 1 if request.locations and not request.remote else 2
    queries = []
    for index, role in enumerate(request.roles[:limit]):
        skills = " ".join(_rotate(request.keywords, start=index * per_query, count=per_query))
        parts = [f'"{role}"', skills, place, _ATS_QUERY]
        queries.append(" ".join(part for part in parts if part).strip())
    return queries


def _rotate(items: tuple[str, ...], *, start: int, count: int) -> list[str]:
    if not items:
        return []
    return [items[(start + offset) % len(items)] for offset in range(min(count, len(items)))]


def candidate_from_hit(
    hit: SearchHit, *, query_index: int, roles: tuple[str, ...]
) -> Candidate | RejectReason:
    parts = urlsplit(hit.url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        return RejectReason.UNSAFE_DOMAIN
    title = _clean(hit.title)
    evidence = HitEvidence(
        url=hit.url[:2048],
        title=title,
        snippet=_clean(hit.description, 300),
        query_index=query_index,
    )
    segments = [s for s in parts.path.split("/") if s]

    provider = _ATS_HOSTS.get(host)
    if provider is not None:
        if not segments:
            return RejectReason.UNIDENTIFIED_EMPLOYER
        token = segments[0]
        if _is_aggregator(token):
            return RejectReason.AGGREGATOR
        role, company = _ats_title(title, provider, roles)
        if role is not None and not _relevant(role, roles):
            return RejectReason.IRRELEVANT
        return Candidate(
            source=CandidateSource.ATS_BOARD,
            company_name=company or _from_token(token),
            ats_provider=provider,
            ats_token=token,
            role_titles=[role] if role else [],
            evidence=[evidence],
        )

    registrable = registrable_domain(host)
    if registrable in THIRD_PARTY_DOMAINS:
        role, company = _job_board_title(title)
        if company is None:
            return RejectReason.UNIDENTIFIED_EMPLOYER
        if role is not None and not _relevant(role, roles):
            return RejectReason.IRRELEVANT
        return Candidate(
            source=CandidateSource.JOB_BOARD,
            company_name=company,
            role_titles=[role] if role else [],
            evidence=[evidence],
        )

    if not any(segment.lower() in _CAREERS_SEGMENTS for segment in segments[:2]):
        return RejectReason.IRRELEVANT
    domain = research_target(registrable)
    if domain is None:
        return RejectReason.UNSAFE_DOMAIN
    return Candidate(
        source=CandidateSource.COMPANY_SITE,
        company_name=None,
        domain=domain,
        role_titles=[],
        evidence=[evidence],
    )


def resolve_from_hits(name: str, hits: list[SearchHit]) -> str | None | RejectReason:
    """The first hit on a non-third-party site, if its domain matches the
    name. A mismatch is refused rather than taken: the first result for a
    short name is often a namesake."""
    for hit in hits:
        host = (urlsplit(hit.url).hostname or "").lower()
        if not host:
            continue
        registrable = registrable_domain(host)
        if registrable in THIRD_PARTY_DOMAINS:
            continue
        domain = research_target(registrable)
        if domain is None:
            return RejectReason.UNSAFE_DOMAIN
        return domain if name_matches_domain(name, domain) else RejectReason.NAME_DOMAIN_MISMATCH
    return None


def name_matches_domain(name: str, domain: str) -> bool:
    label = re.sub(r"[^a-z0-9]", "", domain.split(".")[0].lower())
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in _NAME_NOISE]
    if not label or not words:
        return False
    joined = "".join(words)
    if label == joined or (len(joined) >= 4 and joined in label):
        return True
    # "Acme Robotics" -> acme.com, "Linear" -> linear.app; the first word
    # alone has to be distinctive enough not to match by accident.
    return len(words[0]) >= 4 and (label == words[0] or label.startswith(words[0]))


def resolution_query(name: str) -> str:
    return f'"{name}" official website'


def _ats_title(
    title: str | None, provider: str, roles: tuple[str, ...]
) -> tuple[str | None, str | None]:
    if not title:
        return None, None
    match = _ROLE_AT.match(title)
    if match:
        return _clean(match["role"]), _clean(match["company"])
    if provider == "lever":
        match = _LEVER.match(title)
        if match:
            role, company = _clean(match["role"]), _clean(match["company"])
            # Lever's own page reads "Company - Role"; search engines often
            # show "Role - Company". Whichever side names a target role is it.
            if company and role and _relevant(company, roles) and not _relevant(role, roles):
                return company, role
            return role, company
    return _clean(title.split("|")[0]), None


# Job sites that run their own board on an ATS (jobs.lever.co/jobgether): the
# postings are other companies' roles. Job sites only: Reddit or GitHub on an
# ATS are hiring for themselves.
_AGGREGATOR_TOKENS = frozenset(
    {
        "jobgether",
        "himalayas",
        "remoteok",
        "weworkremotely",
        "flexjobs",
        "bebee",
        "jooble",
        "adzuna",
        "jobrapido",
        "talentcom",
        "ziprecruiter",
        "simplyhired",
        "careerbuilder",
        "workshub",
        "remoteco",
        "dice",
        "otta",
        "builtin",
        "wellfound",
    }
)


def _is_aggregator(token: str) -> bool:
    return re.sub(r"[^a-z0-9]", "", token.lower()) in _AGGREGATOR_TOKENS


def _job_board_title(title: str | None) -> tuple[str | None, str | None]:
    if not title:
        return None, None
    for pattern in (_LINKEDIN, _INDEED, _ROLE_AT):
        match = pattern.match(title)
        if match:
            return _clean(match["role"]), _clean(match["company"])
    return None, None


def _relevant(role_title: str, roles: tuple[str, ...]) -> bool:
    title_words = set(re.findall(r"[a-z0-9+#]+", role_title.lower()))
    for role in roles:
        words = [w for w in re.findall(r"[a-z0-9+#]+", role.lower()) if len(w) > 2]
        if words and any(w in title_words for w in words):
            return True
    return False


def _from_token(token: str) -> str:
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", token) if part)[:_MAX_FIELD]


def _clean(value: str | None, limit: int = _MAX_FIELD) -> str | None:
    if not value:
        return None
    text = re.sub(r"\s+", " ", value).strip(" -|•·")
    return text[:limit] or None
