"""Small pure text rules the steps share. No network, no database."""

from __future__ import annotations

import hashlib
import re
import unicodedata

_SPACE = re.compile(r"\s+")
_NOT_SLUG = re.compile(r"[^a-z0-9]+")
_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})


def squash(text: str | None) -> str:
    return _SPACE.sub(" ", (text or "")).strip()


def clip(text: str | None, limit: int) -> str:
    value = squash(text)
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def _comparable(text: str) -> str:
    return squash(unicodedata.normalize("NFKC", text).translate(_QUOTES)).casefold()


def quote_found(quote: str | None, text: str | None) -> bool:
    """The quote is words that were read: an exact match after spacing,
    quote marks and case are made the same. Nothing looser."""
    if not quote or not text:
        return False
    wanted = _comparable(quote)
    return len(wanted) >= 8 and wanted in _comparable(text)


def content_hash(*parts: str | None) -> str:
    joined = "\x1f".join(squash(part) for part in parts)
    return hashlib.sha256(joined.encode()).hexdigest()[:32]


def slugify(text: str, *, limit: int = 60) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    slug = _NOT_SLUG.sub("-", ascii_text.lower()).strip("-")
    return slug[:limit].rstrip("-") or "item"


def unique_slug(text: str, taken: set[str]) -> str:
    base = slugify(text)
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    taken.add(slug)
    return slug


def stable_key(*parts: object) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode()).hexdigest()[:20]
