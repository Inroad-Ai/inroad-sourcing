"""Who a job posting itself names: the role it reports to ("you will report
to our VP of Engineering") and a person to contact about it ("Hiring
manager: Sara Ahmed"). Pure and deterministic, a phrase match and never a
guess: a posting that names nobody yields nothing.

An email is kept only next to a name and only on the company's own domain,
read verbatim from the posting."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

MAX_CONTACTS = 3
_EXCERPT_CHARS = 300
_PHRASE_CHARS = 120


class ContactRelation(StrEnum):
    REPORTS_TO = "reports_to"
    HIRING_CONTACT = "hiring_contact"


@dataclass(frozen=True)
class PostingContact:
    relation: ContactRelation
    name: str | None
    title: str | None
    email: str | None
    excerpt: str


_TRIGGERS = (
    (
        ContactRelation.REPORTS_TO,
        re.compile(
            r"\b(?:report(?:s|ing)?\s+(?:directly\s+)?(?:in)?to|be\s+managed\s+by"
            r"|under\s+the\s+(?:leadership|guidance|direction)\s+of)\s+",
            re.I,
        ),
    ),
    (
        ContactRelation.HIRING_CONTACT,
        re.compile(
            r"\b(?:(?P<role>hiring\s+manager|recruiter|talent\s+partner)|point\s+of\s+contact"
            r"|contact\s+person)"
            r"\s*(?:is|:|-|–)\s*"
            r"|\b(?:reach\s+out\s+to|get\s+in\s+touch\s+with|questions\?\s*(?:contact|email)?)\s+",
            re.I,
        ),
    ),
)
_TITLE_WORD = re.compile(
    r"\b(?:head|vp|vice\s+president|director|manager|lead|cto|ceo|coo|cpo|cfo|founder"
    r"|co-?founder|chief|president|principal|recruiter|talent|partner|officer|controller"
    r"|counsel|supervisor|ciso)\b",
    re.I,
)
_NAME = re.compile(r"^[A-Z][a-z'’-]+(?:\s+[A-Z][a-z'’-]+){1,2}$")
# Capitalized words that are part of a team or department, never a person's name.
_NOT_NAME = frozenset(
    [
        "our",
        "the",
        "your",
        "a",
        "an",
        "their",
        "this",
        "engineering",
        "product",
        "data",
        "team",
        "people",
        "talent",
        "design",
        "sales",
        "marketing",
        "operations",
        "platform",
        "growth",
        "security",
        "finance",
        "services",
        "legal",
        "community",
        "pharmacy",
        "offline",
        "online",
        "creative",
        "business",
        "global",
        "international",
        "regional",
        "group",
        "department",
        "office",
        "technology",
        "research",
        "support",
        "success",
        "strategy",
        "org",
        "organization",
        "media",
        "retail",
        "ads",
        "unit",
        "division",
        "ranking",
    ]
)
_LEADING = re.compile(r"^(?:our|the|a|an|your|their|directly)\s+", re.I)
# Where a title phrase ends: "Head of Data and work with ..." is "Head of Data".
_TITLE_END = re.compile(
    r"\s+(?:and|who|which|to|on|as|while|with|in|at|for|from|throughout|during|across)\s+"
)
_EMAIL = re.compile(r"[\w.+-]+@((?:[\w-]+\.)+[a-z]{2,})", re.I)
# A full stop inside "jane@acme.com" does not end the sentence.
_SENTENCE_END = re.compile(r"[.;!?](?=\s|$)|\n")


def posting_contacts(text: str | None, *, domain: str) -> list[PostingContact]:
    if not text:
        return []
    found: dict[tuple[str, str], PostingContact] = {}
    for relation, trigger in _TRIGGERS:
        for match in trigger.finditer(text):
            contact = _contact(text, match, relation, domain)
            if contact is None:
                continue
            key = (relation.value, (contact.name or contact.title or "").lower())
            known = found.get(key)
            if known is None and len(found) < MAX_CONTACTS:
                found[key] = contact
            elif known is not None:
                # "Hiring manager: Jane Doe" then "reach out to Jane Doe at jane@...".
                found[key] = PostingContact(
                    relation=relation,
                    name=known.name,
                    title=known.title or contact.title,
                    email=known.email or contact.email,
                    excerpt=known.excerpt if known.email or not contact.email else contact.excerpt,
                )
    return list(found.values())


def _contact(
    text: str, match: re.Match[str], relation: ContactRelation, domain: str
) -> PostingContact | None:
    phrase = _phrase(text, match.end())
    name, title = _name_and_title(phrase)
    role = match.groupdict().get("role")
    if role and not title:
        title = " ".join(role.split()).capitalize()
    sentence = _sentence(text, match.start(), match.end())
    email = _own_email(sentence, domain) if name else None
    if relation is ContactRelation.REPORTS_TO and not (name or title):
        return None
    # A recruiter phrase with only a title ("contact the recruiter") names nobody.
    if relation is ContactRelation.HIRING_CONTACT and not name:
        return None
    return PostingContact(
        relation=relation, name=name, title=title, email=email, excerpt=sentence[:_EXCERPT_CHARS]
    )


def _phrase(text: str, start: int) -> str:
    window = text[start : start + _PHRASE_CHARS]
    end = _SENTENCE_END.search(window)
    return window[: end.start()] if end else window


def _sentence(text: str, start: int, end: int) -> str:
    left = max((m.end() for m in _SENTENCE_END.finditer(text, 0, start)), default=0)
    right_match = _SENTENCE_END.search(text, end)
    right = right_match.start() + 1 if right_match else len(text)
    return " ".join(text[left:right].split())


def _name_and_title(phrase: str) -> tuple[str | None, str | None]:
    """The first two comma or bracket separated parts: "Sara Ahmed, our VP
    of Engineering", "the CTO (Ali Khan)", or just "the Head of Data". After
    a title only a bracketed name counts: "Head of Sales, Payward Services"
    names a team."""
    name = title = None
    for index, part in enumerate(re.split(r"(?=\()|[,)]", phrase)[:2]):
        bracketed = part.startswith("(")
        part = part.lstrip("(")
        part = _LEADING.sub("", part.strip(" -–:"))
        part = _LEADING.sub("", part)
        if not part:
            continue
        head = _TITLE_END.split(part, maxsplit=1)[0].strip()
        if title is None and _TITLE_WORD.search(head):
            title = head
        elif name is None and _is_name(head) and (index == 0 or bracketed or title is None):
            name = head
    return name, title


def _is_name(candidate: str) -> bool:
    return bool(_NAME.match(candidate)) and not any(
        word.lower() in _NOT_NAME for word in candidate.split()
    )


def _own_email(sentence: str, domain: str) -> str | None:
    for match in _EMAIL.finditer(sentence):
        host = match.group(1).lower()
        if host == domain or host.endswith("." + domain):
            return match.group(0)
    return None
