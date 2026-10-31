"""Deterministic locale-prefix filtering for discovered URLs. Many sites
serve the same pages under language prefixes (/de/about, /fr/about); left
alone these translated duplicates compete for the same crawl slots and
produce non-English facts. This drops the non-English locale variants when
the site's own default language is English, so the slots go to distinct
English pages instead.

Pure and metadata-only: no network, no LLM. Keyed off the homepage's
declared <html lang> (the site default) and the leading path segment, both
matched against ISO 639-1 language codes so a real two-letter page segment
is not mistaken for a locale."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.domain.website_discovery import DiscoveredPage

_LOCALE_SHAPE = re.compile(r"^[a-z]{2}(?:[-_][a-z]{2,4})?$")

# ISO 639-1 two-letter language codes. A leading path segment is only taken
# for a locale when its language subtag is one of these, so a segment like
# /us or /go is left alone.
_ISO_639_1_CODES = (
    "aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce "
    "ch co cr cs cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr "
    "fy ga gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is "
    "it iu ja jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln "
    "lo lt lu lv mg mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv "
    "ny oc oj om or os pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk "
    "sl sm sn so sq sr ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw "
    "ty ug uk ur uz ve vi vo wa wo xh yi yo za zh zu"
)
_ISO_639_1 = frozenset(_ISO_639_1_CODES.split())


def _language_subtag(value: str) -> str:
    return re.split(r"[-_]", value.strip().lower(), maxsplit=1)[0]


def leading_locale(path: str) -> str | None:
    """The URL path's leading locale segment (e.g. "de", "en-us"), or None
    when the first segment is not an ISO 639-1 locale."""
    segments = [segment for segment in path.split("/") if segment]
    if not segments:
        return None
    first = segments[0].lower()
    if _LOCALE_SHAPE.match(first) and _language_subtag(first) in _ISO_639_1:
        return first
    return None


def is_english_locale(locale: str | None) -> bool:
    """A missing locale (the default, unprefixed page) counts as English."""
    return locale is None or _language_subtag(locale) == "en"


def site_defaults_to_english(homepage_lang: str | None) -> bool:
    """Whether the site's default language is English. A missing <html lang>
    is treated as English so translated prefixes are still dropped; a fully
    non-English site declares its language and is left untouched."""
    return homepage_lang is None or _language_subtag(homepage_lang) == "en"


def _without_locale(path: str) -> str:
    rest = path.lstrip("/").split("/", 1)
    return "/" + (rest[1] if len(rest) > 1 else "")


def english_only(
    pages: list[DiscoveredPage], *, site_default_english: bool
) -> tuple[list[DiscoveredPage], int]:
    """Returns (kept pages, dropped count). Only filters English-default
    sites; a non-English site keeps every page so it still yields documents.

    A language-code segment alone is not proof of a translation: /hr/benefits
    or /it/services are ordinary English sections. Locale pages are dropped
    only when the site shows it uses locale prefixes: an /en/ page, or a
    prefixed page mirroring an unprefixed one (/de/about next to /about)."""
    if not site_default_english:
        return list(pages), 0
    paths = [urlsplit(page.normalized_url).path for page in pages]
    unprefixed = {_trim(path) for path in paths if leading_locale(path) is None}
    site_uses_prefixes = any(
        (locale := leading_locale(path)) is not None
        and (_language_subtag(locale) == "en" or _trim(_without_locale(path)) in unprefixed)
        for path in paths
    )
    if not site_uses_prefixes:
        return list(pages), 0
    kept: list[DiscoveredPage] = []
    dropped = 0
    for page, path in zip(pages, paths, strict=True):
        if is_english_locale(leading_locale(path)):
            kept.append(page)
        else:
            dropped += 1
    return kept, dropped


def _trim(path: str) -> str:
    return path.rstrip("/") or "/"
