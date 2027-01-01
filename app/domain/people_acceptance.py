"""Acceptance rules for names, titles and contact channels. Pure.


Precision over recall: anything doubtful is refused with a reason, never
repaired. Above all, an email is never decoded, completed or inferred:
protected or obfuscated markup (Cloudflare email protection, "[at]",
HTML-entity '@') is the publisher saying "don't harvest this", and is
refused - detection only, there is deliberately no decoder here."""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum

from app.domain.page_words import names_a_page, states_money
from app.domain.people import MAX_TITLE_CHARS, ChannelSubject, ProfileHost
from app.domain.people_keys import (
    email_domain,
    email_value_key,
    name_key_form,
    normalize_name,
    profile_value_key,
)
from app.domain.people_titles import has_lexicon_term

# --- names -------------------------------------------------------------------


class NameRejection(StrEnum):
    LENGTH = "length"
    TOKEN_COUNT = "token_count"
    FORBIDDEN_CHARACTER = "forbidden_character"
    TOO_FEW_LETTER_TOKENS = "too_few_letter_tokens"
    HEADING = "heading"
    COMPANY_ALIAS = "company_alias"
    ALL_CAPS = "all_caps"


@dataclass(frozen=True)
class NameDecision:
    display_name: str | None
    rejection: NameRejection | None = None

    @property
    def accepted(self) -> bool:
        return self.display_name is not None


_FORBIDDEN_IN_NAME = re.compile(r"[0-9@/:,;|<>=_#%*+]")

# Words that, alone or together, make a section heading or boilerplate
# rather than a person: "Our Team", "Meet the Founders", "Board of
# Directors", "Advisory Board".
_HEADING_WORDS = frozenset(
    {
        "about", "advisors", "advisory", "board", "careers", "company", "contact",
        "council", "directors", "executive", "executives", "founders", "investors",
        "leadership", "management", "meet", "members", "news", "of", "our", "people",
        "press", "staff", "team", "the", "us", "who", "we", "are", "join", "partners",
        "customers", "clients", "testimonials", "speakers", "and",
    }
)  # fmt: skip


def accept_name(raw: str, *, company_aliases: Collection[str] = ()) -> NameDecision:
    display = normalize_name(raw)
    if not 3 <= len(display) <= 80:
        return NameDecision(None, NameRejection.LENGTH)
    if _FORBIDDEN_IN_NAME.search(display):
        return NameDecision(None, NameRejection.FORBIDDEN_CHARACTER)
    tokens = display.split()
    if not 2 <= len(tokens) <= 5:
        return NameDecision(None, NameRejection.TOKEN_COUNT)
    if sum(1 for token in tokens if token[0].isalpha()) < 2:
        return NameDecision(None, NameRejection.TOO_FEW_LETTER_TOKENS)
    form = name_key_form(display)
    if names_a_page(display) or all(word in _HEADING_WORDS for word in form.split()):
        return NameDecision(None, NameRejection.HEADING)
    aliases = {name_key_form(alias) for alias in company_aliases if alias.strip()}
    if form in aliases or any(alias and form.startswith(alias + " ") for alias in aliases):
        return NameDecision(None, NameRejection.COMPANY_ALIAS)
    letters = [char for char in display if char.isalpha()]
    if len(tokens) > 3 and letters and all(char.isupper() for char in letters):
        return NameDecision(None, NameRejection.ALL_CAPS)
    return NameDecision(display)


# --- titles ------------------------------------------------------------------


class TitleRejection(StrEnum):
    LENGTH = "length"
    TOKEN_COUNT = "token_count"
    SENTENCE = "sentence"
    NAME_LIKE = "name_like"
    MONEY = "money"


@dataclass(frozen=True)
class TitleDecision:
    title: str | None
    rejection: TitleRejection | None = None

    @property
    def accepted(self) -> bool:
        return self.title is not None


_SENTENCE_BREAK = re.compile(r"[.!?]\s+[A-Z]")


def accept_title(raw: str) -> TitleDecision:
    """A title is short, not prose, and - if it reads like a person's name -
    must contain a lexicon term. "Jane Doe" in the title slot is a second
    name (a layout we misread), not a title; "Head Chef" is a title."""
    title = " ".join(raw.split())
    if not 2 <= len(title) <= MAX_TITLE_CHARS:
        return TitleDecision(None, TitleRejection.LENGTH)
    if not title[0].isalnum() and title[0] != "(":
        return TitleDecision(None, TitleRejection.SENTENCE)  # ", and we act for ..."
    if len(title.split()) >= 12:
        return TitleDecision(None, TitleRejection.TOKEN_COUNT)
    if _SENTENCE_BREAK.search(title) or (title.endswith(".") and len(title.split()) > 6):
        return TitleDecision(None, TitleRejection.SENTENCE)
    if states_money(title):
        return TitleDecision(None, TitleRejection.MONEY)
    if accept_name(title).accepted and not has_lexicon_term(title):
        return TitleDecision(None, TitleRejection.NAME_LIKE)
    return TitleDecision(title)


# --- emails ------------------------------------------------------------------


class EmailRefusal(StrEnum):
    MALFORMED = "malformed"
    PERSONAL_DOMAIN = "personal_domain"
    PROTECTED = "protected"


# Generic inboxes: a company channel, never a person's.
ROLE_INBOX_LOCAL_PARTS = frozenset(
    {
        "info", "hello", "hi", "press", "media", "pr", "careers", "jobs", "recruiting",
        "talent", "hr", "support", "help", "sales", "contact", "team", "admin",
        "privacy", "legal", "security", "investors", "ir", "partners", "office",
        "noreply", "no-reply", "billing", "marketing", "events", "community",
    }
)  # fmt: skip


@dataclass(frozen=True)
class EmailDecision:
    subject: ChannelSubject | None
    value: str | None = None
    value_key: str | None = None
    refusal: EmailRefusal | None = None

    @property
    def accepted(self) -> bool:
        return self.subject is not None


def _domain_matches(address_domain: str, company_domain: str) -> bool:
    company = company_domain.strip().lower().rstrip(".")
    company = company[4:] if company.startswith("www.") else company
    return bool(company) and (address_domain == company or address_domain.endswith("." + company))


def classify_email(
    raw: str, *, company_domain: str, protected_markup: bool = False
) -> EmailDecision:
    """Route one published address. `protected_markup` is the extractor's
    report (is_protected_email_markup) for the card the address came from:
    if any protection or obfuscation was present, nothing from that card is
    taken as an email, even text that happens to parse."""
    if protected_markup:
        return EmailDecision(None, refusal=EmailRefusal.PROTECTED)
    value_key = email_value_key(raw)
    if value_key is None:
        return EmailDecision(None, refusal=EmailRefusal.MALFORMED)
    if not _domain_matches(email_domain(value_key), company_domain):
        # Personal or third-party domain: not stored at all (minimization).
        return EmailDecision(None, refusal=EmailRefusal.PERSONAL_DOMAIN)
    local = value_key.split("@", 1)[0].split("+", 1)[0]
    subject = ChannelSubject.COMPANY if local in ROLE_INBOX_LOCAL_PARTS else ChannelSubject.PERSON
    return EmailDecision(subject, value=raw.strip(), value_key=value_key)


_PROTECTION_PATTERNS = (
    re.compile(r"/cdn-cgi/l/email-protection", re.IGNORECASE),
    re.compile(r"data-cfemail", re.IGNORECASE),
    re.compile(r"__cf_email__", re.IGNORECASE),
    # Bracketed or spelled-out "at"/"dot": jane [at] acme [dot] com,
    # jane(at)acme.com, jane AT acme DOT com.
    re.compile(r"[\[\(\{<]\s*at\s*[\]\)\}>]", re.IGNORECASE),
    re.compile(r"[\[\(\{<]\s*dot\s*[\]\)\}>]", re.IGNORECASE),
    re.compile(r"\w\s+AT\s+\w[\w.-]*\s+DOT\s+\w"),
    re.compile(r"\w\s+at\s+\w[\w-]*\s+dot\s+(com|org|net|io|co|ai)\b", re.IGNORECASE),
    # Entity- or percent-encoded '@' in markup, and a mailto assembled by
    # script: the address is not plainly published.
    re.compile(r"&#0*64;|&#x0*40;|&commat;", re.IGNORECASE),
    re.compile(r"mailto:[^\"'\s>]*%40", re.IGNORECASE),
    re.compile(r"javascript:[^\"'>]*mail", re.IGNORECASE),
    re.compile(r"\bunicode-bidi\s*:\s*bidi-override", re.IGNORECASE),
)


def is_protected_email_markup(fragment: str) -> bool:
    """True if a card's raw markup shows any email protection or
    obfuscation. Detection only: this module never decodes, and no other
    module may either (a test enforces there is no decoder)."""
    return any(pattern.search(fragment) for pattern in _PROTECTION_PATTERNS)


# --- profile links -----------------------------------------------------------


@dataclass(frozen=True)
class ProfileDecision:
    host: ProfileHost | None
    value: str | None = None
    value_key: str | None = None

    @property
    def accepted(self) -> bool:
        return self.host is not None


def classify_profile_link(raw: str) -> ProfileDecision:
    parsed = profile_value_key(raw)
    if parsed is None:
        return ProfileDecision(None)
    host, value_key = parsed
    return ProfileDecision(host, value=raw.strip(), value_key=value_key)
