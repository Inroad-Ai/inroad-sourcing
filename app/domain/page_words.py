"""Text a page prints beside its people that is not about a person."""

from __future__ import annotations

import re

# One of these is enough to make it the name of a page ("Cookie Policy", "Privacy
# Notice", "Terms of Use"), where a heading needs all of its words to be one.
_PAGE_WORDS = frozenset(
    {
        "cookies", "policy", "policies", "privacy", "terms", "conditions", "settings",
        "preferences", "disclaimer", "copyright", "sitemap", "gdpr", "accessibility", "login",
        "faq", "faqs",
    }
)  # fmt: skip
# A figure from the page beside the name, "over £100bn", is not what someone does.
_MONEY = re.compile(r"[$£€]\s?\d")


def names_a_page(raw: str) -> bool:
    return not _PAGE_WORDS.isdisjoint(re.findall(r"[a-z]+", raw.lower()))


def states_money(raw: str) -> bool:
    return bool(_MONEY.search(raw))
