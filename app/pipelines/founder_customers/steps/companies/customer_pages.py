"""A competitor's customer page, read as markdown (Olostep): where it is,
and the company names on it. Pure: no network.

Customer pages mostly show logos, so names come from image alt texts
("![Acme logo](...)") and from links to other companies' sites. What is left
is noisy on purpose; the model then keeps only real company names, and every
name it keeps must be one of these, written the same way."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from app.discovery.scope_policy import registrable_domain

_LINK = re.compile(r"(!?)\[([^\]]{0,200})\]\(\s*<?([^)\s>]+)>?[^)]*\)")
_CUSTOMERS_PATH = re.compile(
    r"/(customers?|clients?|case-?stud(y|ies)|success-?stor(y|ies)|stories)(/|$)", re.IGNORECASE
)
_CUSTOMERS_TEXT = re.compile(
    r"^\s*(our\s+)?(customers?|clients?|case studies|customer stories|success stories)\s*$",
    re.IGNORECASE,
)
_LOGO_WORDS = re.compile(
    r"\b(logo|logotype|icon|wordmark|brand mark|image|img|photo|picture)\b", re.IGNORECASE
)
_FILE = re.compile(r"\.(png|jpe?g|svg|webp|gif|avif)\b", re.IGNORECASE)
_NOT_A_NAME = frozenset(
    {
        "arrow", "avatar", "award", "badge", "capterra", "case study", "close", "customer",
        "customers", "download", "g2", "gartner", "headshot", "home", "learn more", "menu",
        "play", "quote", "read more", "read the story", "see all", "star", "video",
        "watch", "watch video",
    }
)  # fmt: skip
# A name with one of these words is a badge or a rating, not a customer.
_NOISE_WORDS = frozenset({"award", "badge", "capterra", "g2", "gartner", "rating", "stars"})
MAX_NAME_CHARS = 40
MAX_NAME_WORDS = 5


def _host(url: str) -> str | None:
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return registrable_domain(host) if host else None


def _links(markdown: str, base_url: str):
    for match in _LINK.finditer(markdown):
        is_image, text, target = match.group(1) == "!", match.group(2), match.group(3)
        url = urljoin(base_url, target)
        if url.startswith(("http://", "https://")):
            yield is_image, text.strip(), url


def customers_link(markdown: str, page_url: str) -> str | None:
    """The link on a competitor's page to its own customers page: same site,
    and a path or link text that says customers, case studies or stories.
    A plain /customers path wins over a story or case-study page."""
    site = _host(page_url)
    found: list[str] = []
    for is_image, text, url in _links(markdown, page_url):
        if is_image or _host(url) != site:
            continue
        path = urlsplit(url).path
        if _CUSTOMERS_PATH.search(path) or _CUSTOMERS_TEXT.match(text):
            found.append(url.split("#", 1)[0])
    if not found:
        return None
    return min(found, key=lambda u: (not re.search(r"/customers/?$", u), len(u)))


def _clean(text: str) -> str:
    text = _FILE.sub("", text)
    text = _LOGO_WORDS.sub("", text)
    text = re.sub(r"[_|]+", " ", text)
    return " ".join(text.strip(" -–—:,.").split())


def customer_names(markdown: str, page_url: str, *, competitor: str, limit: int) -> list[str]:
    """Names from logo alt texts and from links to other sites, cleaned and
    de-duplicated, at most `limit`. The competitor's own name is never one."""
    site = _host(page_url)
    own = competitor.casefold()
    names: list[str] = []
    seen: set[str] = set()
    for is_image, text, url in _links(markdown, page_url):
        if not is_image and _host(url) == site:
            continue  # the competitor's own navigation
        name = _clean(text)
        key = name.casefold()
        if (
            not name
            or len(name) > MAX_NAME_CHARS
            or len(name.split()) > MAX_NAME_WORDS
            or not re.search(r"[a-zA-Z]", name)
            or key in _NOT_A_NAME
            or _NOISE_WORDS & set(key.split())
            or own in key
            or key in seen
        ):
            continue
        seen.add(key)
        names.append(name)
        if len(names) == limit:
            break
    return names
