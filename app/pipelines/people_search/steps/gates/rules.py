"""Code-only checks on each person. Every check returns the reason a person
is removed, or None, so each is counted in the result's "removed"."""

from __future__ import annotations

import re

from app.pipelines.people_search.schemas.search import FoundPerson
from app.pipelines.people_search.steps.plan.rules import STOP_WORDS

NOT_NAME_WORDS = frozenset(
    {"team", "admin", "contact", "support", "hello", "info", "careers", "sales"}
)
_NAME_WORD = re.compile(r"^[^\W\d_][^\W\d_'.\-]*(?:['.\-][^\W\d_]*)*\.?$")
_WORD = re.compile(r"[^\W_]+")
_NOT_WANTED = re.compile(
    r"\b(advisor|adviser|advisory|investor|angel|board member|board of directors|"
    r"non-executive director)\b",
    re.IGNORECASE,
)


def words(text: str | None) -> list[str]:
    out = []
    for word in _WORD.findall((text or "").lower()):
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        out.append(word)
    return out


def norm_name(name: str) -> str:
    return " ".join(name.lower().split())


def real_name(person: FoundPerson) -> str | None:
    parts = person.name.split()
    if len(parts) < 2 or not all(_NAME_WORD.match(p) for p in parts):
        return "not_a_name"
    if any(p.lower().strip(".") in NOT_NAME_WORDS for p in parts):
        return "not_a_name"
    # A page that gives only a role: "Senior Director of Product", Runna.
    # Or part of it: "Principal Product Manager", "... (Data Platform)".
    named = set(words(person.name))
    if named <= set(words(person.title)) and named & FUNCTION_WORDS:
        return "not_a_name"
    return None


def name_in_quote(person: FoundPerson) -> str | None:
    ok = person.sources and all(person.name in s.quote for s in person.sources)
    return None if ok else "name_not_in_quote"


def has_title_or_org(person: FoundPerson) -> str | None:
    return None if person.title or person.org else "no_title_or_org"


# Words that narrow a role without changing it: a "Startup Founder" is a founder.
MODIFIERS = frozenset(
    {"startup", "senior", "junior", "lead", "principal", "staff", "early", "stage", "aspiring"}
)
# What a person does, as opposed to the field they do it in.
FUNCTION_WORDS = frozenset(
    {"manager", "engineer", "developer", "designer", "director", "head", "lead", "officer",
     "founder", "cofounder", "co", "ceo", "cto", "cfo", "coo", "cmo", "cpo", "vp", "vice",
     "president", "chief", "specialist", "analyst", "consultant", "partner", "owner"}
)  # fmt: skip
# A leader of a field: "Head of Product" leads product, so it fits "Product Manager".
LEAD_WORDS = frozenset({"head", "lead", "director", "vp", "chief"})
_NOT_CURRENT = re.compile(r"\b(former|formerly|previously|retired)\b|\bex-", re.IGNORECASE)


def _with_joined(title: list[str]) -> set[str]:
    """The title's words, and each two side by side as one: "head teacher"
    and "headteacher" are the same job, as are "co-founder" and "cofounder"."""
    return {*title, *(a + b for a, b in zip(title, title[1:], strict=False))}


def role_fits(title: str | None, roles: list[str]) -> bool:
    """A role fits when all its words are in the title, or when the title
    leads the role's field (head, lead, director, vp, chief). Case-insensitive;
    modifier words are not required. The API's team_pages.title_fits is the
    same rule."""
    have = _with_joined(words(title))
    for role in roles:
        wanted = [w for w in words(role) if w not in STOP_WORDS and w not in MODIFIERS]
        if wanted and (all(w in have for w in wanted) or "".join(wanted) in have):
            return True
        field = [w for w in wanted if w not in FUNCTION_WORDS]
        if field and all(w in have for w in field) and have & LEAD_WORDS:
            return True
    return False


def current_role(person: FoundPerson) -> str | None:
    return "not_current" if _NOT_CURRENT.search(person.title or "") else None


# The founder of a restaurant is a "restaurant owner".
OWNER_WORDS = frozenset({"owner", "founder", "cofounder", "proprietor", "restaurateur"})


def profession_fits(title: str | None, roles: list[str], page: str) -> bool:
    """A "Nurse Practice Educator" on an intensive care page is an ICU nurse:
    the title names the profession, and the page names its field. Never for
    words such as "manager", which are no profession by themselves."""
    have, about = _with_joined(words(title)), _with_joined(words(page))
    for role in roles:
        *field, profession = [w for w in words(role) if w not in STOP_WORDS] or [""]
        if not field or not all(w in about for w in field):
            continue
        if profession in OWNER_WORDS and have & OWNER_WORDS:
            return True
        if profession in have and not {*field, profession} & FUNCTION_WORDS:
            return True
    return False


def role_fit(person: FoundPerson, roles: list[str], page: str = "") -> str | None:
    """`page` is what the search said about the person's page."""
    if not roles or role_fits(person.title, roles) or profession_fits(person.title, roles, page):
        return None
    return "role_does_not_fit"


def not_skipped(person: FoundPerson, skip_names: set[str], skip_domains: set[str]) -> str | None:
    if norm_name(person.name) in skip_names:
        return "skipped_name"
    domain = (person.org_domain or "").lower()
    if domain and any(domain == d or domain.endswith("." + d) for d in skip_domains):
        return "skipped_domain"
    return None


def wanted_kind(person: FoundPerson, kinds: list[str]) -> str | None:
    if "investor" in kinds:
        return None
    return "advisor_investor_or_board" if _NOT_WANTED.search(person.title or "") else None


def not_left_out(person: FoundPerson, leave_out: list[str]) -> str | None:
    have = words(f"{person.title or ''} {person.org or ''}")
    text = " ".join(have)
    for term in leave_out:
        wanted = " ".join(words(term))
        if wanted and re.search(rf"\b{re.escape(wanted)}\b", text):
            return "left_out"
    return None


def dedup_key(person: FoundPerson) -> str:
    """Same person: same name, and the same org or the same profile link."""
    tie = (
        (person.org or person.org_domain or "").lower().strip()
        or person.links.linkedin
        or person.links.github
        or person.links.website
        or ""
    )
    return f"{norm_name(person.name)}|{tie}"


def same_person(one: FoundPerson, other: FoundPerson) -> bool:
    """The same name with a company missing on one side, or written shorter:
    "Kate Spade" and "Kate Spade New York"."""
    if norm_name(one.name) != norm_name(other.name):
        return False
    a, b = words(one.org), words(other.org)
    shorter, longer = sorted((a, b), key=len)
    return longer[: len(shorter)] == shorter


def merge(into: FoundPerson, other: FoundPerson) -> None:
    urls = {s.url for s in into.sources}
    into.sources += [s for s in other.sources if s.url not in urls]
    into.found_by = list(dict.fromkeys(into.found_by + other.found_by))
    into.title = into.title or other.title
    into.org = into.org or other.org
    into.org_domain = into.org_domain or other.org_domain
    into.place = into.place or other.place
    into.email = into.email or other.email
    into.context = into.context or other.context
    into.open_to_talk = into.open_to_talk or other.open_to_talk
    for field in ("website", "linkedin", "github", "contact"):
        if getattr(into.links, field) is None:
            setattr(into.links, field, getattr(other.links, field))
