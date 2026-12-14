"""Which of the model's groups and people are kept. A link is always a
search result's own, and only given when the result is the group's own page;
the name and quote must be written in the result, and platforms whose terms
don't allow this are never used. Pure."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from app.pipelines.founder_customers.schemas.customer_search import (
    CustomerKind,
    FoundCustomer,
    Proof,
)
from app.pipelines.founder_customers.schemas.groups import GroupPick
from app.pipelines.founder_customers.shared.result_items import ResultItem
from app.pipelines.founder_customers.shared.text import MAX_NAME_CHARS, name_key, quote_of

# Reddit, LinkedIn and X are out by the 2026-10-26 and 2026-11-07 source
# decisions (inroad-docs); the others ask for the same thing in their terms.
NOT_ALLOWED_DOMAINS = frozenset(
    {
        "linkedin.com",
        "x.com",
        "twitter.com",
        "reddit.com",
        "facebook.com",
        "instagram.com",
        "tiktok.com",
        "threads.net",
        "quora.com",
    }
)
FOUND_BY = "web_search"
# Pages about many groups, or about someone, whatever the model says.
_LIST_TITLE = re.compile(r"\b(best|top|guide)\b|^\W*\d+\s", re.IGNORECASE)
# Named by another page, a subreddit is still Reddit.
# Sites that host many groups: elsewhere, one website is one group.
_GROUP_HOSTS = frozenset(
    {"meetup.com", "discord.com", "slack.com", "github.com", "google.com", "substack.com"}
    | {"youtube.com", "wordpress.com", "eventbrite.com", "telegram.me", "t.me"}
)
_SUBREDDIT = re.compile(r"^/?r/\w", re.IGNORECASE)
# An app store page is not the group's own, and nobody joins there.
_APP_STORES = ("https://play.google.com/", "https://apps.apple.com/")
_ABOUT_OTHERS = frozenset({"wikipedia.org", "crunchbase.com", "medium.com"})


def allowed_results(items: Sequence[ResultItem]) -> list[ResultItem]:
    return [item for item in items if item.domain and item.domain not in NOT_ALLOWED_DOMAINS]


def _is_own_page(pick: GroupPick, item: ResultItem) -> bool:
    return (
        pick.own_page
        and item.domain not in _ABOUT_OTHERS
        and not item.url.startswith(_APP_STORES)
        and not _LIST_TITLE.search(item.title)
    )


def _site(item: ResultItem) -> str:
    return item.url if item.domain in _GROUP_HOSTS else item.domain


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold()


def groups_from_picks(
    picks: Sequence[GroupPick],
    *,
    results: Sequence[ResultItem],
    kinds: Mapping[str, CustomerKind],
    max_quote_chars: int,
    limit: int,
) -> list[FoundCustomer]:
    by_number = {r.number: r for r in results}
    own_pages: list[FoundCustomer] = []
    only_named: list[FoundCustomer] = []
    seen: set[str] = set()
    for pick in picks:
        item = by_number.get(pick.result)
        name = " ".join(pick.name.split())
        if item is None or pick.type not in kinds or not name or len(name) > MAX_NAME_CHARS:
            continue
        if _SUBREDDIT.match(name):
            continue
        written = (_plain(item.title), _plain(item.snippet))
        if not any(_plain(name) in text for text in written):
            continue  # a name the result doesn't have
        quote = quote_of(pick.quote, max_quote_chars)
        real = quote and any(_plain(quote) in text for text in written)
        if not real or _plain(quote) == _plain(name):  # a bare name shows nothing
            quote = quote_of(item.snippet or item.title, max_quote_chars)
        own_page = _is_own_page(pick, item)
        keys = {name_key(name) or _plain(name)} | ({_site(item)} if own_page else set())
        if keys & seen:
            continue
        seen |= keys
        (own_pages if own_page else only_named).append(
            FoundCustomer(
                kind=kinds[pick.type],
                name=name,
                url=item.url if own_page else None,
                customer_type=pick.type,
                why=f'Found by a web search for "{item.query}".',
                rank=1,
                proof=[Proof(quote=quote, url=item.url)],
                found_by=[FOUND_BY],
            )
        )
    best = (own_pages + only_named)[:limit]
    return [found.model_copy(update={"rank": i + 1}) for i, found in enumerate(best)]
