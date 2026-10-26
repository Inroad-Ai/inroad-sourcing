"""Company aliases for named-subject matching (DESIGN.md section 5).

Sources, all first-party: the site's own `og:site_name`, JSON-LD
Organization / publisher names, and the registrable domain's label
("acme" for acme.com). An alias is usable only if it is long enough and is
not a common word: "Notion raises..." on notion.so is fine because the
item is first-party, but "Linear" or "Notion" must never establish a third
party as the subject - so the stoplist errs toward refusing. A refused
alias still leaves first-person statements ("we raised") available on the
company's own pages.

Matching (app/signals/classifier.py) is case-insensitive on the alias but
requires the matched text to be capitalized as a proper noun, so the domain
label "acme" matches "Acme raises" but never "acme raises".
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.discovery.scope_policy import registrable_domain

_MIN_ALIAS_CHARS = 3
_MAX_ALIAS_CHARS = 60
_SUFFIXES = re.compile(
    r"[\s,]+(?:inc\.?|incorporated|llc|ltd\.?|limited|gmbh|corp\.?|corporation|co\.|plc|"
    r"s\.a\.|ag|b\.v\.|blog|news|newsroom|press|press room|engineering blog)$",
    re.IGNORECASE,
)
# Words that are also company names often enough to be dangerous. Not a
# dictionary: the point is to refuse the obvious collisions.
COMMON_WORDS = frozenset(
    [
        "a",
        "about",
        "all",
        "also",
        "and",
        "any",
        "app",
        "apps",
        "are",
        "as",
        "at",
        "be",
        "blog",
        "by",
        "can",
        "cloud",
        "company",
        "data",
        "day",
        "for",
        "from",
        "get",
        "go",
        "group",
        "hello",
        "help",
        "home",
        "how",
        "in",
        "inc",
        "is",
        "it",
        "its",
        "labs",
        "linear",
        "me",
        "more",
        "my",
        "new",
        "news",
        "no",
        "notion",
        "now",
        "of",
        "on",
        "one",
        "open",
        "our",
        "out",
        "over",
        "people",
        "press",
        "product",
        "products",
        "the",
        "team",
        "this",
        "to",
        "today",
        "up",
        "us",
        "we",
        "what",
        "when",
        "who",
        "with",
        "work",
        "world",
        "you",
        "your",
    ]
)


@dataclass(frozen=True)
class CompanyAliases:
    usable: tuple[str, ...]
    refused: tuple[str, ...]

    @classmethod
    def build(cls, site: str, site_names: tuple[str, ...] | list[str] = ()) -> CompanyAliases:
        raw = [_domain_label(site), *site_names]
        usable: list[str] = []
        refused: list[str] = []
        for name in raw:
            alias = clean_name(name)
            if not alias:
                continue
            target = usable if _usable(alias) else refused
            if alias.lower() not in {a.lower() for a in usable + refused}:
                target.append(alias)
        # Longest first, so "Acme Robotics" wins over "Acme" at one position.
        return cls(usable=tuple(sorted(usable, key=len, reverse=True)), refused=tuple(refused))

    @classmethod
    def from_names(cls, names: tuple[str, ...] | list[str]) -> CompanyAliases:
        """Aliases from names alone - no domain label. For third-party
        sources, where a name has to come from the company's own site
        metadata to be trusted at all."""
        usable: list[str] = []
        refused: list[str] = []
        for name in names:
            alias = clean_name(name)
            if alias and alias.lower() not in {a.lower() for a in usable + refused}:
                (usable if _usable(alias) else refused).append(alias)
        return cls(usable=tuple(sorted(usable, key=len, reverse=True)), refused=tuple(refused))

    def matches(self, text: str) -> bool:
        return any(alias.lower() == text.strip().lower() for alias in self.usable + self.refused)


def _domain_label(site: str) -> str:
    registrable = registrable_domain(site)
    return registrable.split(".")[0] if "." in registrable else registrable


def clean_name(name: str) -> str:
    """The name with spacing collapsed and trailing legal or section suffixes
    ("Inc.", "GmbH", "Blog") removed, as written otherwise."""
    value = " ".join(name.split())
    previous = None
    while previous != value:
        previous, value = value, _SUFFIXES.sub("", value).strip()
    return value


def _usable(alias: str) -> bool:
    lowered = alias.lower()
    return (
        _MIN_ALIAS_CHARS <= len(alias) <= _MAX_ALIAS_CHARS
        and not lowered.isdigit()
        and lowered not in COMMON_WORDS
        and any(char.isalpha() for char in alias)
    )
