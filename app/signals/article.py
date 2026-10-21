"""Company news/press/blog page parsing: what signal collection needs from
one HTML page, nothing more. The body text is classified in memory and only
ever leaves as a bounded excerpt - it is never persisted (DESIGN.md
section 8).

Publication date, in order of trust: JSON-LD `datePublished` on an
article-like object, `<meta property="article:published_time">`, then a
`<time datetime>` marked as the publication date or inside the page's
<article>. `dateModified` and the like are never used."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, cast

from bs4 import BeautifulSoup, Tag

from app.discovery.url_normalizer import resolve
from app.domain.signals import PublishedAt, PublishedAtSource
from app.net.identity import CRAWLER_PRODUCT_TOKEN
from app.signals.dates import parse_datetime
from app.signals.feeds import discover_feed_links, link_rels
from app.signals.text import collapse, truncate

MAX_BODY_CHARS = 20_000
MAX_DESCRIPTION_CHARS = 1_000
MAX_TITLE_CHARS = 300
_MAX_JSON_LD_CHARS = 200_000

_ROBOTS_META_NAMES = {"robots", CRAWLER_PRODUCT_TOKEN.lower()}
_ARTICLE_TYPES = {
    "article",
    "newsarticle",
    "blogposting",
    "pressrelease",
    "reportagenewsarticle",
    "analysisnewsarticle",
    "techarticle",
}
_ORGANIZATION_TYPES = {"organization", "corporation", "newsmediaorganization"}
# blockquote/figure: testimonials and pull quotes - someone else's words.
_BOILERPLATE = [
    "script",
    "style",
    "noscript",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "svg",
    "blockquote",
    "figure",
]


@dataclass(frozen=True)
class ArticlePage:
    title: str | None
    description: str | None
    published: PublishedAt | None
    # From <meta name="robots"> / our bot's meta only. Combine with the
    # X-Robots-Tag header (app/signals/robots_directives.py) before use.
    directives: frozenset[str]
    canonical_url: str | None
    site_names: tuple[str, ...]
    body_text: str
    body_truncated: bool
    links: list[str] = field(default_factory=list)
    feed_links: list[str] = field(default_factory=list)


def parse_article(html: str, *, url: str) -> ArticlePage:
    soup = BeautifulSoup(html, "html.parser")
    json_ld = list(_json_ld_objects(soup))
    body, truncated = _body_text(soup)
    return ArticlePage(
        title=_title(soup),
        description=_description(soup),
        published=_published(soup, json_ld),
        directives=_directives(soup),
        canonical_url=_canonical(soup, url),
        site_names=_site_names(soup, json_ld),
        body_text=body,
        body_truncated=truncated,
        links=[resolve(url, str(a["href"])) for a in soup.find_all("a", href=True)],
        feed_links=discover_feed_links(html, base_url=url),
    )


def _meta(soup: BeautifulSoup, **attrs: str) -> str | None:
    tag = soup.find("meta", attrs=cast(Any, attrs))
    if isinstance(tag, Tag):
        content = tag.get("content")
        if isinstance(content, str) and content.strip():
            return collapse(content)
    return None


def _title(soup: BeautifulSoup) -> str | None:
    candidates = [_meta(soup, property="og:title")]
    if soup.title and soup.title.string:
        candidates.append(collapse(soup.title.string))
    heading = soup.find("h1")
    if isinstance(heading, Tag):
        candidates.append(collapse(heading.get_text(" ")))
    for candidate in candidates:
        if candidate:
            return truncate(candidate, MAX_TITLE_CHARS)[0]
    return None


def _description(soup: BeautifulSoup) -> str | None:
    value = _meta(soup, name="description") or _meta(soup, property="og:description")
    return truncate(value, MAX_DESCRIPTION_CHARS)[0] if value else None


def _directives(soup: BeautifulSoup) -> frozenset[str]:
    found: set[str] = set()
    for tag in soup.find_all("meta", attrs={"name": True, "content": True}):
        if str(tag["name"]).lower() in _ROBOTS_META_NAMES:
            found.update(part.strip().lower() for part in str(tag["content"]).split(","))
    return frozenset(found - {""})


def _canonical(soup: BeautifulSoup, url: str) -> str | None:
    for link in soup.find_all("link", href=True):
        if "canonical" in link_rels(link):
            return resolve(url, str(link["href"]))
    return None


def _json_ld_objects(soup: BeautifulSoup):
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        if not raw or len(raw) > _MAX_JSON_LD_CHARS:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            continue  # malformed JSON-LD is common; it just contributes nothing
        yield from _flatten(data)


def _flatten(data: Any):
    if isinstance(data, list):
        for item in data:
            yield from _flatten(item)
    elif isinstance(data, dict):
        yield data
        graph = data.get("@graph")
        if isinstance(graph, list):
            yield from _flatten(graph)


def _types(obj: dict) -> set[str]:
    raw = obj.get("@type")
    values = raw if isinstance(raw, list) else [raw]
    return {str(value).lower() for value in values if value}


def _published(soup: BeautifulSoup, json_ld: list[dict]) -> PublishedAt | None:
    for obj in json_ld:
        if _types(obj) & _ARTICLE_TYPES:
            value = obj.get("datePublished")
            parsed = parse_datetime(value) if isinstance(value, str) else None
            if parsed:
                return PublishedAt(parsed, PublishedAtSource.JSON_LD_DATE_PUBLISHED)
    meta = parse_datetime(_meta(soup, property="article:published_time"))
    if meta:
        return PublishedAt(meta, PublishedAtSource.META_ARTICLE_PUBLISHED_TIME)
    time_tag = soup.find("time", attrs={"itemprop": "datePublished", "datetime": True})
    if not isinstance(time_tag, Tag):
        article = soup.find("article")
        time_tag = (
            article.find("time", attrs={"datetime": True}) if isinstance(article, Tag) else None
        )
    if isinstance(time_tag, Tag):
        parsed = parse_datetime(str(time_tag["datetime"]))
        if parsed:
            return PublishedAt(parsed, PublishedAtSource.TIME_ELEMENT)
    return None


def _site_names(soup: BeautifulSoup, json_ld: list[dict]) -> tuple[str, ...]:
    names: list[str] = []
    og = _meta(soup, property="og:site_name")
    if og:
        names.append(og)
    for obj in json_ld:
        candidates = []
        if _types(obj) & _ORGANIZATION_TYPES:
            candidates.append(obj.get("name"))
        publisher = obj.get("publisher")
        if isinstance(publisher, dict) and _types(publisher) & _ORGANIZATION_TYPES:
            candidates.append(publisher.get("name"))
        names.extend(
            collapse(name) for name in candidates if isinstance(name, str) and name.strip()
        )
    return tuple(dict.fromkeys(name for name in names if len(name) <= 100))


def _body_text(soup: BeautifulSoup) -> tuple[str, bool]:
    root = (
        soup.find("article")
        or soup.find("main")
        or soup.find(attrs=cast(Any, {"role": "main"}))
        or soup.body
    )
    if not isinstance(root, Tag):
        return "", False
    for tag in root.find_all(_BOILERPLATE):
        tag.decompose()
    # Block-level text joined by newlines, so sentence splitting has edges.
    text = "\n".join(collapse(chunk) for chunk in root.get_text("\n").split("\n") if chunk.strip())
    return truncate(text, MAX_BODY_CHARS)
