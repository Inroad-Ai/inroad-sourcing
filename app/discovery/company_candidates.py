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
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from app.ats.detector import detect_board
from app.discovery.scope_policy import registrable_domain
from app.discovery.visa_statement import Statement, visa_sponsorship
from app.domain.company_discovery import (
    Candidate,
    CandidateSource,
    DiscoveryRequest,
    HitEvidence,
    RejectReason,
)
from app.domain.job_board import BoardRef, JobProvider, NormalizedJob, WorkplaceType
from app.domain.olostep import SearchHit
from app.utils.countries import country_code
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

# Boards most employers outside tech use: hospitals, schools, hotels, shops.
_WIDE_QUERY = (
    "(site:myworkdayjobs.com OR site:jobs.smartrecruiters.com"
    " OR site:icims.com OR site:recruitee.com)"
)
_WIDE_PROVIDERS = frozenset(
    {
        JobProvider.WORKDAY,
        JobProvider.SMARTRECRUITERS,
        JobProvider.ICIMS,
        JobProvider.RECRUITEE,
        JobProvider.WORKABLE,
    }
)
# SmartRecruiters' own application form, not a company.
_NOT_A_COMPANY = frozenset({"oneclick-ui", "sr-jobs", "my-applications"})
_LEADING_ID = re.compile(r"^(\d{6,})")
_ICIMS_JOB = re.compile(r"/jobs/(\d+)/")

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


def build_wide_queries(request: DiscoveryRequest, *, limit: int) -> list[str]:
    """One search per role of the boards employers outside tech use, where the
    person most wants to work: at home, else where they would move, else
    remote. No skills: they found nothing extra there."""
    city = request.locations[0] if request.locations else None
    country = request.locations[1] if len(request.locations) > 1 else None
    modes = _modes(request)
    if "onsite" in modes:
        place = _place("onsite", city, country, ())[0]
    elif "relocation" in modes and request.relocation_places:
        place = f"({' OR '.join(request.relocation_places)})"
    else:
        place = _place(modes[0], city, country, request.relocation_places)[0]
    return [f'"{role}" {place} {_WIDE_QUERY}'.replace("  ", " ") for role in request.roles[:limit]]


def build_open_web_queries(request: DiscoveryRequest, *, limit: int) -> list[str]:
    """Searches with no ATS site filter, for employers not on those boards:
    onsite requests only, where the city or country is what matters."""
    if "onsite" not in _modes(request) or not request.locations:
        return []
    city = request.locations[0]
    country = request.locations[1] if len(request.locations) > 1 else None
    place = f"({city} OR {country})" if country and country != city else city
    return [f'"{role}" jobs {place}' for role in request.roles[:limit]]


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

    ref = detect_board(hit.url)
    if ref is not None and ref.provider in _WIDE_PROVIDERS:
        return _wide_board_candidate(ref, hit.url, title, evidence, roles)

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


def _wide_board_candidate(
    ref: BoardRef,
    url: str,
    title: str | None,
    evidence: HitEvidence,
    roles: tuple[str, ...],
) -> Candidate | RejectReason:
    if ref.token.lower() in _NOT_A_COMPANY:
        return RejectReason.UNIDENTIFIED_EMPLOYER
    if _is_aggregator(ref.token):
        return RejectReason.AGGREGATOR
    posting = posting_id(ref.provider.value, url)
    if posting is not None and title and not relevant_title(title, roles):
        return RejectReason.IRRELEVANT
    return Candidate(
        source=CandidateSource.ATS_BOARD,
        company_name=_board_title_name(title, ref) if posting is None else _board_company(ref),
        ats_provider=ref.provider.value,
        ats_token=ref.token,
        ats_region=ref.region,
        posting_id=posting,
        role_titles=[title.split("|")[0].strip()] if title and posting else [],
        evidence=[evidence],
    )


def _board_title_name(title: str | None, ref: BoardRef) -> str:
    """A board's home page is titled with its company ("International Schools
    Partnership - Search for Jobs"), when it is titled at all."""
    name = _board_company(ref)
    head = re.split(r"\s+[-–|]\s+", title or "")[0].strip()
    same = re.sub(r"[^a-z0-9]", "", head.lower()).startswith(name.replace(" ", "").lower())
    return head[:_MAX_FIELD] if head and same else name


def _board_company(ref: BoardRef) -> str:
    """The company a board is named after: "OliverBonacini" -> "Oliver
    Bonacini", "careers-ovgcan" -> "Ovgcan", "bupa/EXT_CAREER" -> "Bupa"."""
    name = ref.token.split("/")[0]
    if ref.provider is JobProvider.ICIMS:
        name = re.sub(r"^(?:[a-z]+-)?(?:careers|jobs)-|-(?:careers|jobs)$", "", name)
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    words = re.split(r"[-_\s]+", re.sub(r"\d+$", "", name) or name)
    return " ".join(word[:1].upper() + word[1:] for word in words if word)[:_MAX_FIELD]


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
    if provider == "smartrecruiters":
        match = _LEADING_ID.match(segments[1]) if len(segments) > 1 else None
        return match.group(1) if match else None
    if provider == "icims":
        match = _ICIMS_JOB.search(parts.path + "/")
        return match.group(1) if match else None
    if provider == "workday" and "job" in segments and "_" in segments[-1]:
        return segments[-1].rsplit("_", 1)[1]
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


# Words many different jobs share: a "General Manager" is no match for a
# "Finance Manager", nor a "Sales Engineer" for a "Mechanical Engineer".
_GENERIC_ROLE_WORDS = frozenset(
    {
        "administrator", "advisor", "adviser", "analyst", "and", "assistant", "associate",
        "certified", "chief", "consultant", "coordinator", "developer", "director", "engineer",
        "executive", "experienced", "for", "graduate", "head", "intern", "junior", "lead",
        "leader", "manager", "mid", "officer", "owner", "principal", "qualified", "registered",
        "representative", "senior", "specialist", "staff", "supervisor", "technician", "the",
        "time", "trainee", "with",
    }
)  # fmt: skip
_SOFTWARE_WORDS = frozenset(
    {
        "android", "backend", "frontend", "fullstack", "ios", "java", "javascript", "mobile",
        "node", "php", "python", "react", "software", "web",
    }
)  # fmt: skip
_SOFTWARE_JOBS = frozenset({"developer", "engineer", "programmer"})
_SHORT_ROLE_WORDS = frozenset({"ai", "ml", "qa", "hr", "ui", "ux", "it"})
# One field under many names: an "AI Engineer" or "Data Scientist" opening is
# for a machine learning engineer, while sharing "learning" or "data" with the
# role is not enough ("Learning and Development Specialist", "Data Privacy
# Counsel"). Kept in step with the "ml" family of inroad-api's match_fit.
_ML_ROLE = re.compile(
    r"machine[- ]learning|\bml\b|\bmlops\b|data scientist|deep[- ]learning|\bnlp\b|"
    r"computer vision|\bperception\b|applied scientist|\bllm engineer|"
    r"\bai (?:(?!qa|product|sales|support|test|solutions|content|automation)\w+ )?"
    r"(?:engineer|developer|scientist|researcher)",
    re.I,
)
# A full stack job is half of what a frontend or backend engineer does.
_STACK_HALVES = frozenset({"backend", "frontend"})
# A loose match: right kind of job, another name for it.
_RELATED = 0.4
_JOINED = (
    (re.compile(r"\b(back|front)[\s-]end\b"), r"\1end"),
    (re.compile(r"\bfull[\s-]stack\b"), "fullstack"),
    # French for a team or department head, not a cook.
    (re.compile(r"\bchef(?:\(fe\)|fe)? d(?:e l)?['’]\S+"), ""),
)


def _title_words(title: str) -> set[str]:
    text = title.lower()
    for pattern, joined in _JOINED:
        text = pattern.sub(joined, text)
    words = set(re.findall(r"[a-z0-9+#]+", text))
    return words | {w[:-1] for w in words if len(w) > 4 and w.endswith("s")}


def role_closeness(title: str, roles: tuple[str, ...]) -> float:
    """How close a job title is to the closest searched role: 0 for another
    kind of job, up to 1 when it has every word of the role. What counts is
    the words that name the role ("nurse", "finance", "backend"), not the ones
    every field shares ("manager", "engineer"). A plain software title is a
    loose match for any software role: "Software Engineer" for "Backend"; so is
    a full stack title for a frontend or backend one, and one machine learning
    title for another."""
    have = _title_words(title)
    best = 0.0
    for role in roles:
        words = {w for w in _title_words(role) if len(w) > 2 or w in _SHORT_ROLE_WORDS}
        named = words - _GENERIC_ROLE_WORDS
        if not words:
            continue
        if _ML_ROLE.search(role):
            if _ML_ROLE.search(title):
                shared = len(words & have) / len(words) / 2 if named & have else 0.0
                best = max(best, 0.5 + shared if shared else _RELATED)
        elif not named:  # "Engineer", "Manager": all there is to go by
            best = max(best, len(words & have) / len(words) / 2)
        elif named & have:
            best = max(best, 0.5 + len(words & have) / len(words) / 2)
        elif (
            named & _SOFTWARE_WORDS and "software" in have and have & _SOFTWARE_JOBS
        ) or _shares_the_stack(named, have):
            best = max(best, _RELATED)
    return best


def _shares_the_stack(role: set[str], title: set[str]) -> bool:
    return bool(
        ("fullstack" in title and role & _STACK_HALVES)
        or ("fullstack" in role and title & _STACK_HALVES)
    )


_VISA_FIT = {Statement.OFFERED: 1.0, Statement.NOT_STATED: 0.25, Statement.NOT_OFFERED: 0.0}


# Below any title match, so such a job is only ever the last choice.
OUT_OF_REACH = -1.0
_REMOTE_TEXT = re.compile(r"\bremote\b|home[- ]based|work from home|\bwfh\b|distributed", re.I)
# A remote job may be open well beyond the one country its listing is filed
# under. Which countries each region holds is inroad-api's to say.
_WIDE_AREA = re.compile(
    r"\b(?:worldwide|anywhere|global|globally|international|emea|europe|european union|eu|"
    r"middle east|mena|gcc|gulf|apac|asia|africa|latam|latin america|south america|"
    r"north america|americas)\b",
    re.I,
)


def states_its_place(job: NormalizedJob) -> bool:
    """False for just "Remote": nobody can tell whether it is open to them."""
    return job.country is not None or names_wide_area(job)


def names_wide_area(job: NormalizedJob) -> bool:
    return _WIDE_AREA.search(f"{' '.join(job.locations)} {job.title}") is not None


def out_of_reach(job: NormalizedJob, request: DiscoveryRequest) -> bool:
    """The job surely cannot be taken by this person, who is not moving: tied
    to another country, or office work for someone who only works remotely, or
    the reverse. False whenever the posting leaves it open."""
    home = country_code(request.locations[-1]) if request.locations else None
    if request.relocation or home is None:
        return False
    where = " ".join(job.locations)
    remote = job.workplace_type is WorkplaceType.REMOTE or _REMOTE_TEXT.search(where) is not None
    if remote and request.onsite and not request.remote:
        return True
    if not remote and request.remote and not request.onsite:
        return job.workplace_type is not None
    if remote and names_wide_area(job):
        return False
    countries = {code for code in (job.country, *map(country_code, job.locations)) if code}
    return bool(countries) and home not in countries and not _names(where, request.locations[0])


def place_fit(job: NormalizedJob, request: DiscoveryRequest) -> float:
    """Is the job where the person asked to work: 0.5 in the city or region
    they named, 0.25 elsewhere in its country, below 0 where they cannot take
    it. Moving abroad needs a visa: 1.0 where they would move when the posting
    offers one, 0 when it refuses."""
    if out_of_reach(job, request):
        return OUT_OF_REACH
    if request.remote and job.workplace_type is WorkplaceType.REMOTE:
        # Remote inside the person's own country is surely open to them.
        home = country_code(request.locations[-1]) if request.locations else None
        return 0.5 if home and job.country == home else 0.25
    where = " ".join(job.locations)
    if request.relocation and any(
        _names(where, place) or (country_code(place) or "-") == job.country
        for place in request.relocation_places
    ):
        return _VISA_FIT[visa_sponsorship(job.description_text)]
    if request.locations and (request.onsite or not (request.remote or request.relocation)):
        if _names(where, request.locations[0]):
            return 0.5
        if (country_code(request.locations[-1]) or "-") == job.country:
            return 0.25
    return 0.0


# inroad-api leaves these out of a person's matches (its role_fit.MAX_AGE).
_OLD_AFTER = timedelta(days=90)


def choice_order(
    job: NormalizedJob, roles: tuple[str, ...], place: float, *, now: datetime | None = None
) -> tuple[bool, float, bool, float]:
    """Sorts a person's possible jobs, best last: one posted long ago only when
    there is no newer one, then the closest in title and place, then one that
    says where it is open, then the newest. A job with no date is not taken to
    be old."""
    posted = job.posted_at
    recent = posted is None or (now or datetime.now(UTC)) - posted <= _OLD_AFTER
    fit = role_closeness(job.title, roles) + place
    return recent, fit, states_its_place(job), posted.timestamp() if posted else 0.0


def _names(text: str, place: str) -> bool:
    """Whole words: "UK" is not in "Milwaukee"."""
    return re.search(rf"(?<!\w){re.escape(place)}(?!\w)", text, re.I) is not None


def relevant_title(role_title: str, roles: tuple[str, ...]) -> bool:
    return role_closeness(role_title, roles) > 0


def _from_token(token: str) -> str:
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", token) if part)[:_MAX_FIELD]


def _clean(value: str | None, limit: int = _MAX_FIELD) -> str | None:
    if not value:
        return None
    text = re.sub(r"\s+", " ", value).strip(" -|•·")
    return text[:limit] or None
