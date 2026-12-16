"""What code checks in the page model's answer. A person stays only if the
exact name is in the page's text. The quote is the page's own words around
the name; the URL is the page's. The model supplies neither links nor dates."""

from __future__ import annotations

import re
from datetime import datetime

from app.pipelines.people_search.core.state import Hit
from app.pipelines.people_search.schemas.search import (
    FoundCompany,
    FoundPerson,
    PersonLinks,
    PersonSource,
)
from app.pipelines.people_search.steps.pages.prompt import NamedPerson
from app.pipelines.people_search.steps.search.rules import host_of, is_stop_host

_LINK = re.compile(r"\[([^\]\n]{1,200})\]\((https?://[^)\s]+)\)")
_WINDOW = 140


def readable(text: str) -> str:
    """Markdown links reduced to their words, whitespace collapsed."""
    return " ".join(_LINK.sub(r"\1", text).split())


def links_in(text: str) -> list[tuple[str, str]]:
    return [(" ".join(t.split()), url) for t, url in _LINK.findall(text)]


def quote_for(person: NamedPerson, text: str, max_chars: int) -> str | None:
    """The model's quote when the page has those words, else the page's
    words around the name. None when the name is not on the page."""
    page = readable(text)
    if person.name not in page:
        return None
    given = " ".join(person.quote.split())
    if person.name in given and given in page:
        start = page.index(given)
        end = start + len(given)
    else:
        start = max(0, page.index(person.name) - _WINDOW)
        end = page.index(person.name) + len(person.name) + _WINDOW
    quote = page[start:end].strip()
    if len(quote) > max_chars:
        at = quote.index(person.name)
        cut = max(0, min(at - (max_chars - len(person.name)) // 2, len(quote) - max_chars))
        quote = quote[cut : cut + max_chars].strip()
    return quote if person.name in quote else None


def person_links(name: str, text: str) -> PersonLinks:
    links = PersonLinks()
    for words, url in links_in(text):
        if name not in words:
            continue
        host = host_of(url)
        if (host == "linkedin.com" or host.endswith(".linkedin.com")) and links.linkedin is None:
            links.linkedin = url
        elif host == "github.com" and links.github is None:
            links.github = url
        elif not is_stop_host(host) and links.website is None:
            links.website = url
    return links


def org_domain(org: str | None, text: str) -> str | None:
    if not org:
        return None
    for words, url in links_in(text):
        if words.lower() == org.lower():
            host = host_of(url)
            if host and not is_stop_host(host):
                return host
    return None


def to_person(
    named: NamedPerson, hit: Hit, text: str, *, seen_at: datetime, max_quote_chars: int
) -> FoundPerson | None:
    name = " ".join(named.name.split())
    named = named.model_copy(update={"name": name})
    quote = quote_for(named, text, max_quote_chars)
    if quote is None:
        return None
    return FoundPerson(
        name=name,
        title=(named.title or "").strip() or None,
        org=(named.org or "").strip() or None,
        org_domain=org_domain(named.org, text),
        links=person_links(name, text),
        sources=[PersonSource(url=hit.url, kind=hit.kind, quote=quote, seen_at=seen_at)],
        found_by=[hit.kind],
    )


def companies_in_list(hit: Hit, text: str, limit: int) -> list[FoundCompany]:
    """Companies a "Top 10" page links to, by code: its outbound links."""
    found: list[FoundCompany] = []
    seen: set[str] = {hit.host}
    for words, url in links_in(text):
        host = host_of(url)
        if not host or host in seen or is_stop_host(host) or len(words) > 80:
            continue
        seen.add(host)
        found.append(FoundCompany(domain=host, name=words, source_url=hit.url, why=hit.title[:160]))
        if len(found) == limit:
            break
    return found
