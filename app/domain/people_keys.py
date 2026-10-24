"""Canonical normalization and identity keys for people data (PR #8). Pure.
See docs/people/DESIGN.md section 5.2.

Every key here is a format: once rows exist, changing one silently stops
old and new observations (and suppressions) matching. Each key carries a
version tag in its hashed message, and the tests pin golden vectors, so a
change is a deliberate migration, never an accident.

The display name keeps what the page published (diacritics, case) after
removing decoration; only the *key* folds case and diacritics. Nothing
here is fuzzy: no nicknames, initials or transliteration (section 7)."""

from __future__ import annotations

import hashlib
import re
import struct
import unicodedata
from collections.abc import Iterable, Sequence
from urllib.parse import urlsplit

from app.domain.people import MAX_EMAIL_CHARS, MAX_PROFILE_URL_CHARS, ProfileHost

# --- canonical encoding ------------------------------------------------------


class CanonicalEncodingError(ValueError):
    """A field is not in canonical form. Raised rather than normalized:
    a second, divergent normalization is how keys stop matching."""


def is_canonical_field(value: str) -> bool:
    if not value or not unicodedata.is_normalized("NFC", value):
        return False
    return not any(unicodedata.category(char) in ("Cc", "Cf") for char in value)


def length_prefixed(value: str) -> bytes:
    """4-byte big-endian length, then the UTF-8 bytes. Unambiguous: no field
    content can imitate a boundary, so ("ab", "c") != ("a", "bc")."""
    if not is_canonical_field(value):
        raise CanonicalEncodingError("field is empty, not NFC, or has control/format chars")
    data = value.encode("utf-8")
    return struct.pack(">I", len(data)) + data


def encode_fields(fields: Sequence[str]) -> bytes:
    return b"".join(length_prefixed(value) for value in fields)


def _digest(label: str, fields: Sequence[str]) -> str:
    return hashlib.sha256(encode_fields((label, *fields))).hexdigest()


# --- names -------------------------------------------------------------------

_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]|\{[^{}]*\}")
_HONORIFICS = frozenset({"dr", "mr", "mrs", "ms", "mx", "prof"})
_SUFFIXES = frozenset({"phd", "mba", "cpa", "md", "jr", "sr", "ii", "iii"})


def _clean_text(raw: str) -> str:
    """NFKC, drop invisible format characters (zero-width space/joiner,
    bidi marks - a classic way to make two equal-looking names differ),
    and turn every kind of whitespace into one space."""
    text = unicodedata.normalize("NFKC", raw)
    text = "".join(char for char in text if unicodedata.category(char) not in ("Cf", "Cc"))
    return " ".join(text.split())


def _token_core(token: str) -> str:
    return token.replace(".", "").rstrip(",").lower()


def normalize_name(raw: str) -> str:
    """The display form: decoration removed, the published spelling kept.

    'Dr. Jane  Doe, PhD (she/her)' -> 'Jane Doe'. Parenthesized and
    bracketed content goes entirely - that is how former names ("née") and
    pronouns are never stored (DESIGN.md section 5.5)."""
    text = _clean_text(raw)
    previous = None
    while previous != text:
        previous = text
        text = _BRACKETED.sub(" ", text)
    tokens = text.split()
    while tokens and _token_core(tokens[0]) in _HONORIFICS:
        tokens.pop(0)
    while tokens and _token_core(tokens[-1]) in _SUFFIXES:
        tokens.pop()
    display = " ".join(tokens).strip(" ,")
    return unicodedata.normalize("NFC", display)


def name_key_form(raw: str) -> str:
    """The comparison form: display form, casefolded, combining marks
    removed. 'José Núñez' and 'JOSE NUNEZ' share a key form; 'Jon' and
    'Jonathan' never do."""
    folded = normalize_name(raw).casefold()
    stripped = "".join(
        char for char in unicodedata.normalize("NFKD", folded) if not unicodedata.combining(char)
    )
    return unicodedata.normalize("NFC", stripped)


def name_key(raw: str) -> str:
    """Domain-independent name key (the person identity is (domain,
    name_key)). Full sha256, no truncation."""
    form = name_key_form(raw)
    if not form:
        raise CanonicalEncodingError("empty name")
    return _digest("name:v1", (form,))


# --- titles ------------------------------------------------------------------

_TITLE_SEPARATORS = re.compile(r"\s*[,\-–—/|]\s*")


def normalize_title(raw: str) -> str:
    """'Co-Founder & CEO' and 'co-founder and ceo' share a form; so do
    'VP, Sales' and 'VP - Sales'."""
    text = _clean_text(raw).casefold()
    text = text.replace("&", " and ")
    text = _TITLE_SEPARATORS.sub(", ", text)
    text = " ".join(text.split()).strip(" ,")
    return unicodedata.normalize("NFC", text)


def title_key(raw: str) -> str:
    form = normalize_title(raw)
    if not form:
        raise CanonicalEncodingError("empty title")
    return _digest("title:v1", (form,))


# --- emails ------------------------------------------------------------------

_LOCAL_PART = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]{1,64}$")
_DOMAIN_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def email_domain(value_key: str) -> str:
    return value_key.rsplit("@", 1)[1]


def email_value_key(raw: str) -> str | None:
    """The comparison form of an address exactly as published, or None if it
    is not one plain address. Never repairs, completes or decodes anything:
    a malformed address is refused, not fixed (DESIGN.md invariant 5)."""
    text = raw.strip()
    if not text or len(text) > MAX_EMAIL_CHARS or text.count("@") != 1:
        return None
    if any(char.isspace() for char in text):
        return None
    local, domain = text.split("@")
    if not _LOCAL_PART.match(local) or local.startswith(".") or local.endswith("."):
        return None
    if ".." in local:
        return None
    try:
        ascii_domain = domain.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    labels = ascii_domain.split(".")
    if len(labels) < 2 or not all(_DOMAIN_LABEL.match(label) for label in labels):
        return None
    if labels[-1].isdigit():
        return None
    return f"{local.lower()}@{ascii_domain}"


# --- profile links -----------------------------------------------------------

_LINKEDIN_PATH = re.compile(r"^/in/[a-z0-9][a-z0-9\-_%]{1,99}$")
_GITHUB_PATH = re.compile(r"^/[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){0,38}$")
_X_PATH = re.compile(r"^/[a-z0-9_]{1,15}$")
_GITHUB_RESERVED = frozenset(
    {
        "about", "apps", "collections", "enterprise", "explore", "features", "login",
        "marketplace", "orgs", "pricing", "settings", "site", "sponsors", "topics",
    }
)  # fmt: skip
_X_RESERVED = frozenset(
    {
        "explore", "hashtag", "home", "i", "intent", "login", "privacy", "search",
        "settings", "share", "signup", "tos",
    }
)  # fmt: skip


def profile_value_key(raw: str) -> tuple[ProfileHost, str] | None:
    """(host, comparison URL) for a profile link on the allow-list, or None.
    Syntactic only: this is never fetched, resolved or checked over the
    network (DESIGN.md section 9). Query and fragment are dropped - they are
    tracking, not identity."""
    text = raw.strip()
    if not text or len(text) > MAX_PROFILE_URL_CHARS or "\\" in text:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or parts.username or parts.password:
        return None
    if port not in (None, 80, 443):
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    try:
        profile_host = ProfileHost(host)
    except ValueError:
        return None
    path = parts.path.lower().rstrip("/")
    if profile_host is ProfileHost.LINKEDIN:
        valid = bool(_LINKEDIN_PATH.match(path))
    elif profile_host is ProfileHost.GITHUB:
        valid = bool(_GITHUB_PATH.match(path)) and path[1:] not in _GITHUB_RESERVED
    else:
        valid = bool(_X_PATH.match(path)) and path[1:] not in _X_RESERVED
    if not valid:
        return None
    return profile_host, f"https://{profile_host.value}{path}"


# --- page revisions ----------------------------------------------------------


def revision_hash(entries: Iterable[Sequence[str]]) -> str:
    """Identity of one page revision: the sha256 of its extracted people
    payload (each entry e.g. (name_key, kind, title_key, channel keys...)),
    order-independent, not of the raw bytes - so cache-busters and tokens in
    the HTML don't create revisions."""
    encoded = sorted(encode_fields(tuple(entry)) for entry in entries)
    return hashlib.sha256(
        encode_fields(("revision:v1",)) + b"".join(length_prefixed_bytes(e) for e in encoded)
    ).hexdigest()


def length_prefixed_bytes(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data
