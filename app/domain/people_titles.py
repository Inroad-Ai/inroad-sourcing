"""Deterministic title lexicon: what a published title's words say
about function and seniority. Pure.

These are labels of the text, not judgments (D2): nothing here orders,
scores or compares people. An unrecognized title is `unknown`, never a
guess. Matching is on whole words of the normalized title, so "Engineering
Manager" matches "engineering" and "manager" but "Managerial" matches
neither.

Any change to the tables below bumps TITLE_LEXICON_VERSION: a role row
records the version that labelled it."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.domain.people import RoleFunction, RoleSeniority
from app.domain.people_keys import normalize_title

TITLE_LEXICON_VERSION = "v1"

_WORD = re.compile(r"[a-z0-9]+")

# Seniority, highest precedence first: the first tier whose phrase appears
# in the title wins, so "Co-founder & CTO" is a founder, "SVP & Chief
# Revenue Officer" is c-level and "VP of Engineering Management" is a VP.
# "vice president" is folded to "vp" before matching (_words), so it is
# never read as the c-level "president".
_SENIORITY: tuple[tuple[RoleSeniority, tuple[str, ...]], ...] = (
    (RoleSeniority.FOUNDER, ("founder", "co founder", "cofounder", "founding partner")),
    (
        RoleSeniority.C_LEVEL,
        (
            "chief", "ceo", "cto", "cfo", "coo", "cmo", "cpo", "cro", "ciso", "cio",
            "cdo", "chro", "clo", "president", "chair", "chairman", "chairwoman",
            "chairperson",
        ),
    ),
    (RoleSeniority.VP, ("vp", "svp", "evp", "avp")),
    (
        RoleSeniority.HEAD_OR_DIRECTOR,
        ("head", "director", "general manager", "managing director"),
    ),
    (RoleSeniority.MANAGER, ("manager", "team lead")),
    (
        RoleSeniority.INDIVIDUAL,
        (
            "engineer", "developer", "designer", "scientist", "analyst", "specialist",
            "associate", "coordinator", "recruiter", "accountant", "architect",
            "consultant", "representative", "administrator", "researcher",
        ),
    ),
)  # fmt: skip

_FUNCTIONS: tuple[tuple[RoleFunction, tuple[str, ...]], ...] = (
    (
        RoleFunction.ENGINEERING,
        (
            "engineer", "engineering", "developer", "software", "devops", "sre",
            "infrastructure", "platform", "cto", "chief technology officer", "technology",
            "technical", "architect",
        ),
    ),
    (RoleFunction.PRODUCT, ("product", "cpo", "chief product officer")),
    (RoleFunction.DESIGN, ("design", "designer", "ux", "ui", "creative")),
    (
        RoleFunction.DATA,
        ("data", "analytics", "scientist", "machine learning", "ml", "ai", "cdo"),
    ),
    (
        RoleFunction.SECURITY,
        ("security", "ciso", "chief information security officer"),
    ),
    (
        RoleFunction.SALES,
        (
            "sales", "account executive", "business development", "bdr", "sdr", "cro",
            "chief revenue officer", "revenue", "partnerships",
        ),
    ),
    (
        RoleFunction.MARKETING,
        (
            "marketing", "cmo", "chief marketing officer", "brand", "growth",
            "communications", "content",
        ),
    ),
    (
        RoleFunction.CUSTOMER,
        ("customer", "customer success", "customer support", "support"),
    ),
    (
        RoleFunction.RECRUITING,
        ("recruiter", "recruiting", "recruitment", "talent acquisition", "talent"),
    ),
    (
        RoleFunction.PEOPLE,
        ("hr", "human resources", "people", "chro", "chief people officer"),
    ),
    (
        RoleFunction.FINANCE,
        (
            "finance", "financial", "cfo", "chief financial officer", "accounting",
            "accountant", "controller", "treasurer",
        ),
    ),
    (
        RoleFunction.LEGAL,
        (
            "legal", "counsel", "general counsel", "attorney", "lawyer", "clo",
            "compliance",
        ),
    ),
    (
        RoleFunction.OPERATIONS,
        ("operations", "ops", "coo", "chief operating officer"),
    ),
    (
        RoleFunction.EXECUTIVE,
        (
            "ceo", "chief executive officer", "president", "founder", "co founder",
            "cofounder", "managing director", "general manager", "chair", "chairman",
            "chairwoman", "chairperson",
        ),
    ),
)  # fmt: skip


@dataclass(frozen=True)
class TitleLabels:
    function: RoleFunction
    seniority: RoleSeniority
    lexicon_version: str = TITLE_LEXICON_VERSION


def _words(title: str) -> tuple[str, ...]:
    words = _WORD.findall(normalize_title(title))
    folded: list[str] = []
    for word in words:
        if word == "president" and folded and folded[-1] == "vice":
            folded[-1] = "vp"
        else:
            folded.append(word)
    return tuple(folded)


def _contains(words: tuple[str, ...], phrase: str) -> bool:
    target = tuple(phrase.split())
    width = len(target)
    return any(words[i : i + width] == target for i in range(len(words) - width + 1))


def label_title(title: str) -> TitleLabels:
    words = _words(title)

    seniority = RoleSeniority.UNKNOWN
    for tier, phrases in _SENIORITY:
        if any(_contains(words, phrase) for phrase in phrases):
            seniority = tier
            break

    matched = {
        function
        for function, phrases in _FUNCTIONS
        if any(_contains(words, phrase) for phrase in phrases)
    }
    specific = matched - {RoleFunction.EXECUTIVE}
    if len(specific) == 1:
        function = next(iter(specific))
    elif len(specific) > 1:
        # "VP Sales & Marketing": known, but not one function. OTHER is a
        # known value on purpose - identity resolution treats it as
        # conflicting with a single function, which errs toward rejecting.
        function = RoleFunction.OTHER
    elif matched:
        function = RoleFunction.EXECUTIVE
    else:
        function = RoleFunction.UNKNOWN
    return TitleLabels(function=function, seniority=seniority)


# Role nouns that carry no function or seniority label but mark a line as
# a title rather than a name ("Strategy Advisor", "Board Member"). They
# change no label, so they do not bump TITLE_LEXICON_VERSION; they never
# set an affiliation kind either (an advisor needs an advisory heading).
ROLE_NOUNS = frozenset(
    {
        "advisor", "adviser", "partner", "member", "fellow", "intern", "assistant",
        "officer", "lead", "principal", "trustee", "secretary", "ambassador",
        "evangelist", "mentor", "emeritus", "observer", "owner", "proprietor",
        # Outside tech. Without them "Dental Hygienist" reads as a person's name.
        "dentist", "orthodontist", "endodontist", "periodontist", "hygienist", "nurse",
        "doctor", "physician", "surgeon", "therapist", "clinician", "practitioner",
        "optometrist", "pharmacist", "veterinarian", "receptionist", "technician",
        "teacher", "headteacher", "headmaster", "headmistress", "tutor", "instructor",
        "solicitor", "barrister", "paralegal", "bookkeeper", "auditor", "trainer",
        "stylist", "chef", "supervisor",
    }
)  # fmt: skip


def names_a_role(title: str) -> bool:
    """Says who someone is ("Sales Executive"), not only a field of work:
    "Provider Data Management" is a menu entry."""
    if label_title(title).seniority is not RoleSeniority.UNKNOWN:
        return True
    return any(word in ROLE_NOUNS or word == "executive" for word in _words(title))


def has_lexicon_term(title: str) -> bool:
    labels = label_title(title)
    if labels.function is not RoleFunction.UNKNOWN or labels.seniority is not RoleSeniority.UNKNOWN:
        return True
    return any(word in ROLE_NOUNS for word in _words(title))
