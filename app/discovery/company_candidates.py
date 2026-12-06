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
from urllib.parse import parse_qs, urlsplit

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
    "jobs.eu.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
}
_EU_HOSTS = frozenset({"jobs.eu.lever.co"})
_GREENHOUSE_JOB = re.compile(r"/jobs/(\d+)")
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
        # Pakistan and Gulf job sites: listings of other companies' roles.
        "rozee.pk",
        "mustakbil.com",
        "bayt.com",
        "naukrigulf.com",
        "gulftalent.com",
        "careerjet.com",
        "naukri.com",
        "dubizzle.com",
        "jobz.pk",
        "glassdoor.co.uk",
        "glassdoor.co.in",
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
    """ATS-restricted queries, one per (role, work mode), up to `limit`:
    board postings name the employer in their URL, so they resolve without
    guessing. Deterministic, so equal requests share the search cache.

    The first round gives each role the next work mode in turn; then each
    role's other modes follow. One query per role left a remote-and-relocation
    profile with a single search of 10 hits, mostly elsewhere (2026-11-14:
    3 of 4 test profiles matched nothing). Modes are worded as
    the 2026-10-31 live test found best (scripts/probe_query_wording.py):
    remote asks for postings open anywhere or in the country, onsite asks for
    the city or country with no skill (skills there returned nothing),
    relocation asks for a stated visa or relocation offer. Skills rotate, so
    the queries cover different ones."""
    city = request.locations[0] if request.locations else None
    country = request.locations[1] if len(request.locations) > 1 else None
    modes = _modes(request)
    roles = list(request.roles)
    first = [(index, modes[index % len(modes)]) for index in range(len(roles))]
    rest = [
        (index, mode) for index in range(len(roles)) for mode in modes if (index, mode) not in first
    ]
    queries: list[str] = []
    for count, (index, mode) in enumerate([*first, *rest][:limit]):
        place, skill_count = _place(mode, city, country, request.relocation_places)
        chosen = (
            request.role_skills[index]
            if index < len(request.role_skills) and request.role_skills[index]
            else _rotate(request.keywords, start=count, count=skill_count)
        )
        skills = " ".join(chosen[:skill_count])
        parts = [f'"{roles[index]}"', skills, place, _ATS_QUERY]
        query = " ".join(part for part in parts if part).strip()
        if query not in queries:
            queries.append(query)
    return queries


def build_open_web_queries(request: DiscoveryRequest, *, limit: int) -> list[str]:
    """Searches with no ATS site filter, for employers not on those boards:
    onsite requests only, where the city or country is what matters."""
    if "onsite" not in _modes(request) or not request.locations:
        return []
    city = request.locations[0]
    country = request.locations[1] if len(request.locations) > 1 else None
    place = f"({city} OR {country})" if country and country != city else city
    return [f'"{role}" jobs {place}' for role in request.roles[:limit]]


def build_runtime_queries(request: DiscoveryRequest, *, limit: int) -> list[str]:
    """Searches with no ATS site filter, so companies hiring on their own
    site or a job board show up too. One per role, then one per skill pair
    with the first role. Deterministic, so equal requests share the cache."""
    city = request.locations[0] if request.locations else None
    country = request.locations[1] if len(request.locations) > 1 else None
    place = f"({city} OR {country})" if country and country != city else (city or "")
    if request.remote:
        place = f"{place} remote".strip()
    queries: list[str] = []
    for index, role in enumerate(request.roles):
        skills = (
            request.role_skills[index]
            if index < len(request.role_skills) and request.role_skills[index]
            else request.keywords
        )
        parts = [f'"{role}"', " ".join(skills[:2]), place, "company hiring careers"]
        queries.append(" ".join(p for p in parts if p).strip())
    if request.roles and len(request.keywords) > 2:
        parts = [f'"{request.roles[0]}"', " ".join(request.keywords[2:4]), place, "jobs"]
        queries.append(" ".join(p for p in parts if p).strip())
    return list(dict.fromkeys(queries))[:limit]


def _modes(request: DiscoveryRequest) -> list[str | None]:
    modes: list[str | None] = []
    if request.remote:
        modes.append("remote")
    # A place with no stated preference is where the person works.
    if request.onsite or (request.locations and not request.remote and not request.relocation):
        modes.append("onsite")
    if request.relocation:
        modes.append("relocation")
    return modes or [None]


def _place(
    mode: str | None, city: str | None, country: str | None, relocation_places: tuple[str, ...]
) -> tuple[str, int]:
    """(place clause, how many skills go with it)."""
    if mode == "remote":
        home = country or city
        return f"remote (worldwide OR anywhere OR global{f' OR {home}' if home else ''})", 1
    if mode == "onsite" and city:
        return (f"({city} OR {country})" if country and country != city else city), 0
    if mode == "relocation":
        offer = '("visa sponsorship" OR relocation)'
        if relocation_places:
            return f"{offer} ({' OR '.join(relocation_places)})", 1
        return offer, 1
    return "", 2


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
        if provider == "greenhouse" and token == "embed":
            # boards.greenhouse.io/embed/job_app?for=<board>&token=<job>: the board is in the query.
            token = (parse_qs(parts.query).get("for") or [""])[0]
            if not token:
                return RejectReason.UNIDENTIFIED_EMPLOYER
        if _is_aggregator(token):
            return RejectReason.AGGREGATOR
        posting = posting_id(provider, hit.url)
        role, company = _ats_title(title, provider, roles)
        if posting is None:
            # A board's home page, usually titled with the company alone: the
            # board is searched for a matching posting once it is read.
            if role is None or not relevant_title(role, roles):
                role, company = None, company or (title.split("|")[0].strip() if title else None)
        elif role is not None and not relevant_title(role, roles):
            return RejectReason.IRRELEVANT
        return Candidate(
            source=CandidateSource.ATS_BOARD,
            company_name=company or _from_token(token),
            ats_provider=provider,
            ats_token=token,
            ats_region="eu" if host in _EU_HOSTS else None,
            posting_id=posting,
            role_titles=[role] if role else [],
            evidence=[evidence],
        )

    if _is_search_redirect(host, parts.path):
        role, company = _search_title(title, roles)
        if company is None or role is None:
            return RejectReason.UNIDENTIFIED_EMPLOYER
        if _is_aggregator(company):
            return RejectReason.AGGREGATOR
        return Candidate(
            source=CandidateSource.SEARCH_TITLE,
            company_name=company,
            role_titles=[role],
            evidence=[evidence],
        )

    registrable = registrable_domain(host)
    if registrable in THIRD_PARTY_DOMAINS:
        role, company = _job_board_title(title)
        if company is None:
            return RejectReason.UNIDENTIFIED_EMPLOYER
        if role is not None and not relevant_title(role, roles):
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


def name_domains_from_hits(name: str, hits: list[SearchHit]) -> list[str]:
    """Sites in a name search's results whose domain matches the name, in
    result order. A candidate to check, never proof by itself: the first
    result for a short name is often a namesake (Skyways, Coda)."""
    domains: list[str] = []
    for hit in hits:
        host = (urlsplit(hit.url).hostname or "").lower()
        registrable = registrable_domain(host) if host else None
        if not registrable or registrable in THIRD_PARTY_DOMAINS:
            continue
        domain = research_target(registrable)
        if domain and domain not in domains and name_matches_domain(name, domain):
            domains.append(domain)
    return domains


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


def posting_id(provider: str, url: str) -> str | None:
    """The posting an ATS URL points at, or None for the board's home page."""
    parts = urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    if provider in ("lever", "ashby"):
        return segments[1] if len(segments) > 1 else None
    if provider == "greenhouse":
        query_id = parse_qs(parts.query).get("gh_jid")
        if query_id and query_id[0].isdigit():
            return query_id[0]
        match = _GREENHOUSE_JOB.search(parts.path)
        return match.group(1) if match else None
    return None


def _is_search_redirect(host: str, path: str) -> bool:
    """Olostep returns some results as google.com/goto links whose target
    is opaque; only the title is usable (about half the hits in the
    2026-10-31 baseline)."""
    return registrable_domain(host) == "google.com" and path.startswith("/goto")


def _search_title(title: str | None, roles: tuple[str, ...]) -> tuple[str | None, str | None]:
    """(role, company) from a result title: "Role at/@ Company", or parts
    split on " - " where one part names a target role and its neighbour is
    the company ("Betr - Frontend Engineer - Mobile", "Senior Frontend
    Engineer - Okendo")."""
    if not title:
        return None, None
    text = title.split("|")[0].strip()
    match = _ROLE_AT.match(text)
    if match and relevant_title(match["role"], roles):
        return _clean(match["role"]), _clean(match["company"])
    parts = [part.strip() for part in re.split(r"\s+[-–]\s+", text) if part.strip()]
    for index, part in enumerate(parts):
        if len(parts) > 1 and relevant_title(part, roles):
            neighbour = parts[1] if index == 0 else parts[index - 1]
            if not relevant_title(neighbour, roles):
                return _clean(part), _clean(neighbour)
    return None, None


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
            if (
                company
                and role
                and relevant_title(company, roles)
                and not relevant_title(role, roles)
            ):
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


def relevant_title(role_title: str, roles: tuple[str, ...]) -> bool:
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
