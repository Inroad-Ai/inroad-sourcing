"""What code checks in the page model's answer. A person stays only if the
exact name is in the page's text. The quote is the page's own words around
the name, cut by code; the URL is the page's; links come from the page. The
model supplies neither links, dates nor quotes that are kept as given."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from urllib.parse import urljoin, urlsplit

from app.pipelines.people_search.core.state import Hit
from app.pipelines.people_search.schemas.search import (
    FoundCompany,
    FoundPerson,
    OpenToTalk,
    PersonLinks,
    PersonSource,
)
from app.pipelines.people_search.shared.openness import phrase_start, sentences
from app.pipelines.people_search.steps.pages.prompt import NamedPerson
from app.pipelines.people_search.steps.search.rules import (
    company_of,
    host_of,
    is_platform_host,
    is_stop_host,
    main_label,
    own_team_company,
)

# [![alt](img)](target), then ![alt](img), then [words](target "title").
_LINKED_IMAGE = re.compile(r"\[\s*!\[[^\]]*\]\([^)]*\)\s*\]\([^)]*\)")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\[\]\n]{1,200})\]\(\s*([^)\s]+)(?:\s+\"[^\"]*\")?\s*\)")
_BARE_URL = re.compile(r"(?:https?://|www\.)[^\s)\]]+")
# Markdown headings, list bullets and emphasis marks: not the page's words.
_HEADING = re.compile(r"(?m)^[ \t]{0,3}#{1,6}[ \t]*")
_BULLET = re.compile(r"(?m)^[ \t]*(?:[-*+]|\d+\.)[ \t]+")
_EMPHASIS = re.compile(r"\*\*|__|`")
# UTF-8 read as Windows-1252: "â€™" for an apostrophe, "Ã©" for "é".
_MOJIBAKE = re.compile(
    "[\u00c2-\u00f4][\u0080-\u00bf\u0152\u0153\u0160\u0161\u0178\u017d\u017e"
    "\u0192\u02c6\u02dc\u2013\u2014\u2018-\u201e\u2020-\u2022\u2026\u2030\u2039\u203a"
    "\u20ac\u2122]+"
)
# A lone lead byte left when the rest of the character was cut off.
_LONE_LEAD = re.compile("[\u00c2\u00e2](?=[\\s,.;:)\\]]|$)")
_SENTENCE_END = re.compile(r"[.!?](?=\s)|\n")
_CLAUSES = re.compile(r"\s*[,;\u2022\u00b7|]\s+|\s+(?:and|&)\s+")
_BEFORE = 60
_AFTER = 140
_AT = re.compile(r"^(?P<title>.+?)\s+(?:at|@)\s+(?P<org>[^,]+)$", re.IGNORECASE)
_WORD = re.compile(r"[^\W_]+")
MAX_ORG_CHARS = 60
MAX_ORG_WORDS = 6


def _fix_bytes(match: re.Match[str]) -> str:
    try:
        return match.group(0).encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return match.group(0)


def repair(text: str) -> str:
    """Characters decoded the wrong way put back; unknown characters dropped."""
    text = _MOJIBAKE.sub(_fix_bytes, text)
    return _LONE_LEAD.sub("", text).replace("\ufffd", "")


def _strip_markup(text: str) -> str:
    text = _IMAGE.sub(" ", _LINKED_IMAGE.sub(" ", repair(text)))
    text = _BARE_URL.sub(" ", _LINK.sub(r"\1", text))
    return _EMPHASIS.sub("", _BULLET.sub("", _HEADING.sub("", text)))


def readable(text: str) -> str:
    """The page as plain words: images gone, links reduced to their words,
    bare URLs dropped, broken characters repaired, whitespace collapsed."""
    return " ".join(_strip_markup(text).split())


def plain_lines(text: str) -> str:
    """readable(), but keeping line breaks as sentence ends."""
    lines = (" ".join(line.split()) for line in _strip_markup(text).splitlines())
    return "\n".join(line for line in lines if line)


def links_in(text: str, base: str = "") -> list[tuple[str, str]]:
    """(words, absolute URL) for every text link, relative ones resolved."""
    found = []
    for words, target in _LINK.findall(_IMAGE.sub(" ", _LINKED_IMAGE.sub(" ", repair(text)))):
        url = urljoin(base, target) if base else target
        if urlsplit(url).scheme in ("http", "https"):
            found.append((" ".join(words.split()), url))
    return found


def _squash(text: str) -> str:
    return "".join(_WORD.findall(text.lower()))


def _snap_start(text: str, start: int) -> int:
    space = text.find(" ", start)
    return start if space == -1 else space + 1


def _snap_end(text: str, end: int) -> int:
    space = text.rfind(" ", 0, end)
    return end if space == -1 else space


def quote_for(name: str, text: str, max_chars: int, others: Sequence[str] = ()) -> str | None:
    """The sentence that names the person, at most 60 characters before the
    name and 140 after, cut at word boundaries with "...". When the sentence
    names others too, only this person's clause. None when the name is not
    on the page."""
    page = plain_lines(text)
    at = page.find(name)
    if at == -1:
        return None
    ends = [m.end() for m in _SENTENCE_END.finditer(page, 0, at)]
    start, lead = (ends[-1] if ends else 0), ""
    if at - start > _BEFORE:
        start, lead = _snap_start(page, at - _BEFORE), "..."
    after = _SENTENCE_END.search(page, at + len(name))
    end, tail = (after.end() if after else len(page)), ""
    if end - (at + len(name)) > _AFTER:
        end, tail = _snap_end(page, at + len(name) + _AFTER), "..."
    sentence = " ".join(page[start:end].split())
    if any(other != name and other in sentence for other in others):
        clause = next((c for c in _CLAUSES.split(sentence) if name in c), sentence)
        sentence, lead, tail = clause.strip(" .,;"), "", ""
    quote = f"{lead}{sentence}{tail}".strip()
    if len(quote) > max_chars:
        quote = quote[: _snap_end(quote, max_chars - 3)] + "..."
    return quote if name in quote else None


def person_links(name: str, text: str, base: str = "") -> PersonLinks:
    """Links whose words hold the name. A link to a page on the same site is
    their profile there."""
    links = PersonLinks()
    for words, url in links_in(text, base):
        if name not in words:
            continue
        host = host_of(url)
        if (host == "linkedin.com" or host.endswith(".linkedin.com")) and links.linkedin is None:
            links.linkedin = url
        elif host == "github.com" and links.github is None:
            links.github = url
        elif host and not is_stop_host(host) and links.website is None:
            links.website = url
    return links


_CONTACT_WORDS = re.compile(
    r"^\W*(contact( us| me)?|get in touch( with (us|me))?)\W*$", re.IGNORECASE
)
_CONTACT_PATHS = frozenset({"contact", "contact-us", "contactus", "contact-me", "get-in-touch"})


def _own_site(website: str | None, page_host: str) -> str | None:
    """The host of the person's own site: a home page linked under their name,
    elsewhere than the page and not on a shared platform."""
    if not website or urlsplit(website).path.strip("/"):
        return None
    host = host_of(website)
    return None if host == page_host or is_platform_host(host) else host


def contact_link(hit: Hit, text: str, website: str | None) -> str | None:
    """A contact page already linked on the page: of the organization whose own
    page this is, or of the person's own site. Never an address, a number or a
    tracked link; no page is read for it."""
    page_host = host_of(hit.url)
    hosts = {_own_site(website, page_host)}
    if hit.kind == "company_site":
        hosts.add(page_host)
    for words, url in links_in(text, hit.url):
        parts = urlsplit(url)
        last = parts.path.rstrip("/").rsplit("/", 1)[-1].lower()
        if not (_CONTACT_WORDS.match(words) or last in _CONTACT_PATHS):
            continue
        host = host_of(url)
        if host not in hosts or is_stop_host(host):
            continue
        if parts.query or "@" in url or "%40" in url:
            continue
        return url
    return None


_HEADING_LINE = re.compile(r"^[ \t]{0,3}#{1,6}\s")
# What may follow a name in the heading of that person's own section.
_AFTER_NAME = re.compile(r"^\s*(?:$|[,|(\u2013\u2014-])")


def _is_own_page(name: str, hit: Hit) -> bool:
    """Their own site, or a profile or speaker page whose address is their name."""
    wanted = _squash(name)
    # ayeshakhan.com, or ayeshakhan.github.io.
    if wanted in (_squash(main_label(hit.host)), _squash(hit.host.split(".")[0])):
        return True
    last = urlsplit(hit.url).path.rstrip("/").rsplit("/", 1)[-1]
    return hit.kind in ("company_site", "event") and _squash(last) == wanted


def _sectioned_sentences(text: str) -> list[tuple[str, str]]:
    """(sentence, the heading it sits under) for the whole page."""
    heading, found = "", []
    for line in repair(text).splitlines():
        plain = readable(line)
        if _HEADING_LINE.match(line):
            heading = plain
        found += [(sentence, heading) for sentence in sentences(plain)]
    return found


def open_to_talk(
    name: str,
    said: str | None,
    hit: Hit,
    text: str,
    *,
    max_chars: int,
    others: Sequence[str] = (),
) -> OpenToTalk | None:
    """The page's whole sentence around what the model pointed at, kept only
    when it is this person's and says they are open. Else None."""
    wanted = " ".join(repair(said or "").split()).strip(" .!\"'\u201c\u201d")
    if not wanted:
        return None
    own_page = _is_own_page(name, hit)
    for sentence, heading in _sectioned_sentences(text):
        if wanted not in sentence:
            continue
        start = phrase_start(sentence, max_chars)
        if start is None or any(other != name and other in sentence for other in others):
            continue
        at = sentence.find(name)
        if at != -1:
            # "Ayesha introduced someone who is happy to" is about someone else.
            between = sentence[at + len(name) : start].strip(" ,")
            theirs = at < start and not re.search(r"\S.*\bwho\b", between)
        else:
            in_section = heading.startswith(name) and _AFTER_NAME.match(heading[len(name) :])
            theirs = own_page or bool(in_section)
        if theirs:
            return OpenToTalk(quote=sentence, url=hit.url)
    return None


def org_domain(org: str | None, text: str, base: str = "") -> str | None:
    if not org:
        return None
    for words, url in links_in(text, base):
        if words.lower() == org.lower():
            host = host_of(url)
            if host and not is_stop_host(host) and host != host_of(base):
                return host
    return None


def checked_org(org: str | None, page_title: str, page: str) -> str | None:
    """A company name, not a headline: short, not the page's title, and its
    words are on the page."""
    org = " ".join(repair(org or "").split()).strip(" ,;:-")
    if not org or len(org) > MAX_ORG_CHARS or len(org.split()) > MAX_ORG_WORDS:
        return None
    title = " ".join(page_title.lower().split())
    if title and (org.lower() == title or title in org.lower()):
        return None
    words = _WORD.findall(org.lower())
    return org if words and all(w in page.lower() for w in words) else None


_PAGE_TITLE_PARTS = re.compile(r"\s+[|\u2013\u2014]\s+|\s+-\s+")
_AT_WORD = re.compile(r"\s+(?:at|@)\s+", re.IGNORECASE)
MIN_PAGE_TITLE_CHARS = 12


def title_without_page_title(title: str | None, page_title: str) -> str | None:
    """A job title the model glued the page's own headline onto ("Head of
    Product at Google at Director of Product: A Career ...") is cut back to the
    role. A second "at" starts the headline, and so does any part of the page
    title found inside the title. None when nothing of a role is left."""
    title = " ".join(repair(title or "").split())
    if not title:
        return None
    lowered = title.lower()
    parts = [page_title, *_PAGE_TITLE_PARTS.split(page_title)]
    for part in sorted({" ".join(p.split()) for p in parts}, key=len, reverse=True):
        if len(part) >= MIN_PAGE_TITLE_CHARS and (at := lowered.find(part.lower())) != -1:
            title, lowered = title[:at].rstrip(" ,;:-|"), lowered[:at]
            break
    seen = list(_AT_WORD.finditer(title))
    if len(seen) > 1:
        title = title[: seen[1].start()]
    title = title.rstrip(" ,;:-|")
    title = re.sub(r"\s+(?:at|@)$", "", title, flags=re.IGNORECASE)
    return title or None


def split_title(title: str | None, org: str | None) -> tuple[str | None, str | None]:
    """'Product Lead at Acme' -> ('Product Lead', 'Acme') when the org is
    empty. Never split on commas."""
    title = " ".join(repair(title or "").split()) or None
    if title and not org and (match := _AT.match(title)):
        return match.group("title").strip(), match.group("org").strip()
    return title, org


def checked_place(place: str | None, page: str) -> str | None:
    place = " ".join(repair(place or "").split())[:80]
    return place if place and place.lower() in page.lower() else None


def to_person(
    named: NamedPerson,
    hit: Hit,
    text: str,
    *,
    seen_at: datetime,
    max_quote_chars: int,
    others: Sequence[str] = (),
) -> FoundPerson | None:
    name = " ".join(repair(named.name).split())
    page = readable(text)
    if not name or name not in page:
        return None
    quote = quote_for(name, text, max_quote_chars, others)
    if quote is None:
        return None
    title, org = split_title(
        title_without_page_title(named.title, hit.title), (named.org or "").strip() or None
    )
    domain: str | None
    if hit.kind == "company_site":
        # The company is the site itself, never a page title.
        org, domain = company_of(hit).name, hit.host
    else:
        org = checked_org(org, hit.title, page)
        domain = org_domain(org, text, hit.url)
        if org is None and (company := own_team_company(hit, page)):
            org, domain = company, hit.host
    links = person_links(name, text, hit.url)
    links.contact = contact_link(hit, text, links.website)
    return FoundPerson(
        name=name,
        title=title,
        org=org,
        org_domain=domain,
        place=checked_place(named.place, page),
        open_to_talk=open_to_talk(
            name, named.open_quote, hit, text, max_chars=max_quote_chars, others=others
        ),
        links=links,
        sources=[PersonSource(url=hit.url, kind=hit.kind, quote=quote, seen_at=seen_at)],
        found_by=[hit.kind],
    )


def companies_in_list(hit: Hit, text: str, limit: int) -> list[FoundCompany]:
    """Companies a "Top 10" page links to, by code: its outbound links."""
    found: list[FoundCompany] = []
    seen: set[str] = {hit.host}
    for words, url in links_in(text, hit.url):
        host = host_of(url)
        if not host or host in seen or is_stop_host(host) or len(words) > 80:
            continue
        seen.add(host)
        found.append(FoundCompany(domain=host, name=words, source_url=hit.url, why=hit.title[:160]))
        if len(found) == limit:
            break
    return found
