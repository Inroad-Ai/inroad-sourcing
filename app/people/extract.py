"""Deterministic people extraction from one first-party page.
Pure: HTML in, typed candidates out - no network, no database, no LLM.

Four methods, in order: JSON-LD Person data, schema.org/Person microdata,
repeated cards (two or more sibling elements of the same shape, each
holding one acceptable name), and repeated lines (two or more names in the
same kind of element, each followed by a role title). A lone name block is never a person.

Everything doubtful is dropped and counted, never repaired:
- regions that are someone else's words or chrome (blockquotes, figures,
  nav, header, footer, aside; testimonial, quote, review, customer, logo,
  author, byline, speaker, event, post and article-card classes);
- card sets under investor, customer, partner, testimonial or speaker
  headings; board and advisor affiliations only from an explicit heading;
- JSON-LD Person nodes on an article page (they are authors), and any
  Person that works for someone else;
- emails in a card whose markup shows protection or obfuscation, emails on
  any other domain, and a personal company address outside a card;
- phone numbers (tel: links are ignored entirely).

Only what the batch contract carries survives: a normalized name, a
title, the affiliation kind, channels as published, and an excerpt of at
most 300 characters cut from the card or JSON-LD node that contains the
name. No page body, biography or JSON-LD document is kept."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import PreformattedString

from app.domain.people import (
    MAX_EXCERPT_CHARS,
    PEOPLE_EXTRACTOR_VERSION,
    AffiliationKind,
    ChannelKind,
    ChannelOrigin,
    ChannelSubject,
    EvidenceRef,
    ExtractionMethod,
    ObservedChannel,
)
from app.domain.people_acceptance import (
    accept_name,
    accept_title,
    classify_email,
    classify_profile_link,
    is_protected_email_markup,
)
from app.domain.people_identity import ChannelCandidate, PersonCandidate
from app.domain.people_keys import name_key, revision_hash, title_key
from app.domain.people_titles import has_lexicon_term, names_a_role


@dataclass(frozen=True)
class ExtractionLimits:
    max_html_chars: int = 2_000_000
    max_jsonld_chars: int = 200_000
    max_candidates: int = 150
    max_card_lines: int = 40
    max_channels_per_card: int = 6


DEFAULT_EXTRACTION_LIMITS = ExtractionLimits()

_REMOVED_TAGS = ("script", "style", "noscript", "template", "svg", "iframe", "form")
_EXCLUDED_TAGS = ("blockquote", "figure", "nav", "header", "footer", "aside")
# WordPress marks a whole page "wp-custom-logo", and the content of an ordinary
# page "post-266 page type-page": neither says what the page is about.
_PAGE_TAGS = ("html", "body", "main")
_WORDPRESS_PAGE = "type-page"
_EXCLUDED_CLASS = re.compile(
    r"testimonial|quote|(?<!p)review|customer|client|logo|author|byline|speaker|(?<!pr)event|"
    r"\bpost\b|post-card|article-card|blog|comment|cookie",
    re.IGNORECASE,
)
# A longer line is a sentence about someone, not their title.
MAX_LINE_TITLE_WORDS = 8
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_EXCLUDED_SECTION = re.compile(
    r"\b(investors?|backed|customers?|clients?|partners?|testimonials?|speakers?|"
    r"what (people|our customers) say|in the press|press)\b",
    re.IGNORECASE,
)
_BOARD_SECTION = re.compile(r"\b(board of directors|board members|our board|board)\b", re.I)
# The company's own leaders, although the heading says "board".
_MANAGEMENT_BOARD = re.compile(
    r"(?<!non-)(?<!non )\b(management board|executive board|board of management)\b", re.I
)
# A heading for a group of the company's own people. It ends the section above
# it even when it reads like a person's name ("Global Leadership").
_STAFF_SECTION = re.compile(
    r"\b(leadership|leaders|managers|management|executives?|executive team|"
    r"our team|the team|founders?)\b",
    re.I,
)
_ADVISOR_SECTION = re.compile(r"\b(advisors?|advisers?|advisory (board|council))\b", re.I)
_TITLE_CLASS = re.compile(r"title|role|position|job|designation", re.IGNORECASE)
_NAME_CLASS = re.compile(r"name", re.IGNORECASE)
_EMAIL_TEXT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_ARTICLE_TYPES = {"article", "blogposting", "newsarticle", "report", "scholarlyarticle"}
_ORGANIZATION_KEYS = ("founder", "founders", "employee", "employees")
_ROBOTS_META_NAMES = {"robots", "introleesourcingbot"}
_SPACES = re.compile(r"\s+")
# The words of a name that are written small: Chesley van der Veen.
_NAME_PARTICLES = frozenset(
    {
        "af", "al", "am", "av", "bin", "binti", "da", "das", "de", "degli", "del", "della",
        "den", "der", "di", "do", "dos", "du", "e", "el", "ibn", "la", "le", "los", "ten", "ter",
        "van", "ver", "vom", "von", "y", "zu", "zum", "zur",
    }
)  # fmt: skip


class PageCompleteness(StrEnum):
    """How far one fetched page can be trusted as a full listing.
    Only CONFIDENT pages are `complete` - the only ones that can count a
    previously listed person as absent."""

    # A supported people structure, at least one accepted person, the whole
    # page read, no extraction cap hit.
    CONFIDENT = "confident"
    # The page was over the size limit or hit the candidate cap.
    TRUNCATED = "truncated"
    # No supported people structure at all (prose, script-rendered, other).
    UNSUPPORTED_LAYOUT = "unsupported_layout"
    # People structure seen, but no person accepted from it.
    ZERO_ACCEPTED = "zero_accepted"
    # Set at assembly: the page held a name that is ambiguous in this run.
    AMBIGUOUS = "ambiguous"


@dataclass
class PageCounters:
    names_rejected: int = 0
    titles_rejected: int = 0
    channels_refused_protected: int = 0
    channels_refused_personal_domain: int = 0
    channels_unattributed: int = 0
    card_sets: int = 0
    structured_people: int = 0


@dataclass(frozen=True)
class PageExtraction:
    page_url: str
    revision_hash: str
    state: PageCompleteness
    candidates: tuple[PersonCandidate, ...]
    company_channels: tuple[ObservedChannel, ...]
    listed_name_keys: frozenset[str]
    counters: PageCounters = field(default_factory=PageCounters)
    limit_hit: bool = False
    extractor_version: str = PEOPLE_EXTRACTOR_VERSION

    @property
    def complete(self) -> bool:
        return self.state is PageCompleteness.CONFIDENT


@dataclass
class _Channel:
    kind: ChannelKind
    value: str
    value_key: str
    origin: ChannelOrigin


@dataclass
class _Raw:
    name: str
    kind: AffiliationKind
    title: str | None
    method: ExtractionMethod
    excerpt: str
    channels: list[_Channel] = field(default_factory=list)
    company: list[_Channel] = field(default_factory=list)


# --- page-level helpers --------------------------------------------------------------------


def _text(value: str) -> str:
    return _SPACES.sub(" ", value).strip()


def read_directives(html: str) -> frozenset[str]:
    """Meta robots directives for us (robots and IntroleeSourcingBot)."""
    soup = BeautifulSoup(html, "html.parser")
    found: set[str] = set()
    for tag in soup.find_all("meta", attrs={"name": True, "content": True}):
        if str(tag["name"]).lower() in _ROBOTS_META_NAMES:
            found.update(part.strip().lower() for part in str(tag["content"]).split(","))
    return frozenset(found - {""})


def site_names(html: str) -> tuple[str, ...]:
    """The company's own names from its homepage metadata (og:site_name,
    JSON-LD Organization name) - used only to refuse a "person" whose name
    is the company's."""
    soup = BeautifulSoup(html, "html.parser")
    names: list[str] = []
    meta = soup.find("meta", attrs={"property": "og:site_name", "content": True})
    if isinstance(meta, Tag):
        names.append(_text(str(meta["content"])))
    for node in _json_ld_nodes(soup, DEFAULT_EXTRACTION_LIMITS):
        if "organization" in _types(node) or "corporation" in _types(node):
            name = node.get("name")
            if isinstance(name, str):
                names.append(_text(name))
    return tuple(dict.fromkeys(name for name in names if name and len(name) <= 80))


def _json_ld_nodes(soup: BeautifulSoup, limits: ExtractionLimits) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for script in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        raw = script.string or ""
        if not raw.strip() or len(raw) > limits.max_jsonld_chars:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and isinstance(item.get("@graph"), list):
                nodes.extend(node for node in item["@graph"] if isinstance(node, dict))
            elif isinstance(item, dict):
                nodes.append(item)
    return nodes


def _types(node: dict[str, Any]) -> set[str]:
    value = node.get("@type")
    values = value if isinstance(value, list) else [value]
    return {str(item).lower() for item in values if isinstance(item, str)}


def _strings(value: Any) -> list[str]:
    values = value if isinstance(value, list) else [value]
    return [item for item in values if isinstance(item, str)]


# --- extraction ------------------------------------------------------------------------------


def extract_people(
    html: str,
    *,
    page_url: str,
    company_domain: str,
    company_aliases: Collection[str] = (),
    limits: ExtractionLimits = DEFAULT_EXTRACTION_LIMITS,
) -> PageExtraction:
    truncated = len(html) > limits.max_html_chars
    soup = BeautifulSoup(html[: limits.max_html_chars], "html.parser")
    counters = PageCounters()
    nodes = _json_ld_nodes(soup, limits)
    article_page = any(_types(node) & _ARTICLE_TYPES for node in nodes)

    raws: list[_Raw] = []
    if not article_page:
        raws += _from_json_ld(nodes, company_domain, company_aliases, counters)
    for tag in soup.find_all(_REMOVED_TAGS):
        tag.decompose()
    _remove_excluded(soup)
    raws += _from_microdata(soup, company_domain, company_aliases, counters)
    raws += _from_cards(soup, company_domain, company_aliases, counters, limits)

    raws = _dedupe(raws)
    limit_hit = len(raws) > limits.max_candidates
    raws = raws[: limits.max_candidates]
    return _finish(raws, page_url, counters, truncated=truncated or limit_hit, limit=limit_hit)


def _remove_excluded(soup: BeautifulSoup) -> None:
    for tag in soup.find_all(_EXCLUDED_TAGS):
        tag.decompose()
    doomed = []
    for tag in soup.find_all(True):
        if tag.name in _PAGE_TAGS or _WORDPRESS_PAGE in (tag.get("class") or []):
            continue
        marker = " ".join(
            [*(tag.get("class") or []), str(tag.get("id") or ""), str(tag.get("role") or "")]
        )
        if marker.strip() and _EXCLUDED_CLASS.search(marker):
            doomed.append(tag)
    for tag in doomed:
        if not tag.decomposed:
            tag.decompose()


def _section_kind(element: Tag) -> AffiliationKind | None:
    """The nearest section heading before the element decides the
    affiliation kind, or excludes the whole set (None). A heading that names
    a section (investors, board, advisors...) is decided first; a heading
    that is a person's name (an earlier card) is skipped."""
    for heading in element.find_all_previous(_HEADINGS, limit=50):
        text = _text(heading.get_text(" "))
        if not text:
            continue
        if _EXCLUDED_SECTION.search(text):
            return None
        if _ADVISOR_SECTION.search(text):
            return AffiliationKind.ADVISOR
        if _MANAGEMENT_BOARD.search(text):
            return AffiliationKind.STAFF
        if _BOARD_SECTION.search(text):
            return AffiliationKind.BOARD
        if _STAFF_SECTION.search(text):
            return AffiliationKind.STAFF
        if _is_name_line(text, ()) is None:
            return AffiliationKind.STAFF
    return AffiliationKind.STAFF


def _classify_email(
    raw: str,
    origin: ChannelOrigin,
    company_domain: str,
    counters: PageCounters,
    *,
    person: list[_Channel],
    company: list[_Channel],
) -> None:
    decision = classify_email(raw, company_domain=company_domain)
    if decision.value is None or decision.value_key is None:
        if decision.refusal and decision.refusal.value == "personal_domain":
            counters.channels_refused_personal_domain += 1
        return
    target = person if decision.subject is ChannelSubject.PERSON else company
    target.append(_Channel(ChannelKind.EMAIL, decision.value, decision.value_key, origin))


def _profile(raw: str, origin: ChannelOrigin, person: list[_Channel]) -> None:
    decision = classify_profile_link(raw)
    if decision.value is not None and decision.value_key is not None:
        person.append(
            _Channel(ChannelKind.PROFILE_LINK, decision.value, decision.value_key, origin)
        )


def _from_json_ld(
    nodes: list[dict[str, Any]],
    company_domain: str,
    aliases: Collection[str],
    counters: PageCounters,
) -> list[_Raw]:
    people: list[dict[str, Any]] = []
    for node in nodes:
        if "person" in _types(node):
            people.append(node)
        if _types(node) & {"organization", "corporation"}:
            for key in _ORGANIZATION_KEYS:
                values = node.get(key)
                for value in values if isinstance(values, list) else [values]:
                    if isinstance(value, dict) and "person" in _types(value):
                        people.append(value)
    raws: list[_Raw] = []
    alias_forms = {_org_key(alias) for alias in aliases}
    for node in people:
        employer = node.get("worksFor") or node.get("affiliation")
        if employer is not None:
            names = [
                item.get("name") if isinstance(item, dict) else item
                for item in (employer if isinstance(employer, list) else [employer])
            ]
            if not any(isinstance(n, str) and _org_key(n) in alias_forms for n in names):
                continue  # works for someone else (or we cannot tell)
        raw_name = node.get("name")
        if not isinstance(raw_name, str):
            continue
        decision = accept_name(raw_name, company_aliases=aliases)
        if decision.display_name is None:
            counters.names_rejected += 1
            continue
        title = _first_title(_strings(node.get("jobTitle")), counters)
        raw = _Raw(
            name=decision.display_name,
            kind=AffiliationKind.STAFF,
            title=title,
            method=ExtractionMethod.JSONLD_PERSON,
            excerpt=_text(" - ".join(filter(None, [raw_name, title])))[:MAX_EXCERPT_CHARS],
        )
        for email in _strings(node.get("email")):
            _classify_email(
                email.removeprefix("mailto:"),
                ChannelOrigin.PAGE_JSONLD,
                company_domain,
                counters,
                person=raw.channels,
                company=raw.company,
            )
        for link in _strings(node.get("sameAs")):
            _profile(link, ChannelOrigin.PAGE_JSONLD, raw.channels)
        counters.structured_people += 1
        raws.append(raw)
    return raws


_ORG_SUFFIX = re.compile(
    r"[,.]?\s+(inc|incorporated|llc|ltd|limited|gmbh|corp|corporation|co|plc|ag|sa|bv|b\.v)\.?$",
    re.IGNORECASE,
)


def _org_key(name: str) -> str:
    key = _text(name).lower()
    previous = None
    while previous != key:
        previous = key
        key = _ORG_SUFFIX.sub("", key).strip()
    return key


def _first_title(values: Iterable[str], counters: PageCounters) -> str | None:
    for value in values:
        decision = accept_title(value)
        if decision.title is not None:
            return decision.title
        counters.titles_rejected += 1
    return None


def _from_microdata(
    soup: BeautifulSoup,
    company_domain: str,
    aliases: Collection[str],
    counters: PageCounters,
) -> list[_Raw]:
    raws: list[_Raw] = []
    for element in soup.find_all(True, attrs={"itemtype": re.compile(r"schema\.org/Person", re.I)}):
        kind = _section_kind(element)
        if kind is None:
            continue
        name_tag = element.find(True, attrs={"itemprop": "name"})
        if not isinstance(name_tag, Tag):
            continue
        decision = accept_name(name_tag.get_text(" "), company_aliases=aliases)
        if decision.display_name is None:
            counters.names_rejected += 1
            continue
        title_tag = element.find(True, attrs={"itemprop": "jobTitle"})
        title = (
            _first_title([title_tag.get_text(" ")], counters)
            if isinstance(title_tag, Tag)
            else None
        )
        title_text = _text(title_tag.get_text(" ")) if isinstance(title_tag, Tag) and title else ""
        raw = _Raw(
            decision.display_name,
            kind,
            title,
            ExtractionMethod.MICRODATA_PERSON,
            _text(f"{name_tag.get_text(' ')} {title_text}")[:MAX_EXCERPT_CHARS],
        )
        _card_channels(element, company_domain, counters, raw, itemprops=True)
        counters.structured_people += 1
        raws.append(raw)
    return raws


def _lines(element: Tag) -> Iterator[tuple[str, Tag]]:
    for node in element.descendants:
        if isinstance(node, PreformattedString):
            continue  # a comment in the source is not on the page
        if isinstance(node, NavigableString) and not isinstance(node.parent, BeautifulSoup):
            text = _text(str(node))
            if text and isinstance(node.parent, Tag):
                yield text, node.parent


def _is_name_line(text: str, aliases: Collection[str]) -> str | None:
    if has_lexicon_term(text):
        return None  # "Product Manager" reads like a name; it is a title
    if is_protected_email_markup(text) or "@" in text:
        return None  # "jane [at] acme [dot] com" is an address, not a name
    letters = [char for char in text if char.isalpha()]
    if (
        letters
        and not any(char.isupper() for char in letters)
        and any(char.lower() != char.upper() for char in letters)
    ):
        return None  # a cased script written all in lowercase: prose, not a name
    display = accept_name(text, company_aliases=aliases).display_name
    if display is None or any(w.islower() and w not in _NAME_PARTICLES for w in display.split()):
        return None  # "Each of our partners is" starts a sentence
    return display


def _is_about(name: str, title: str) -> bool:
    """ "Louise is a forensic accountant" is a sentence about Louise Pennington."""
    words = title.split()
    return len(words) > 1 and words[0] in name.split() and words[1].islower()


def _parse_card(
    card: Tag, aliases: Collection[str], counters: PageCounters, limits: ExtractionLimits
) -> tuple[str, str | None, str] | None:
    """(display name, title, excerpt). The excerpt is the name line and the
    title line as published - never the rest of the card (a biography)."""
    lines = list(_lines(card))
    if not lines or len(lines) > limits.max_card_lines:
        return None
    names: list[tuple[int, str, Tag]] = []
    for index, (text, parent) in enumerate(lines):
        display = _is_name_line(text, aliases)
        if display is not None:
            names.append((index, display, parent))
    distinct = {display for _, display, _ in names}
    if len(distinct) != 1:
        return None  # no name, or a container of several people
    preferred = [
        entry
        for entry in names
        if entry[2].name in (*_HEADINGS, "strong", "b")
        or _NAME_CLASS.search(" ".join(entry[2].get("class") or []))
    ]
    index, display, _ = (preferred or names)[0]
    name_line = lines[index][0]
    title: str | None = None
    title_line = ""
    for text, parent in lines:
        if text == name_line:
            continue
        if _TITLE_CLASS.search(" ".join(parent.get("class") or [])):
            title = _first_title([text], counters)
            title_line = text if title else ""
            break
    if title is None:
        for text, _parent in lines[index + 1 : index + 3]:
            decision = accept_title(text)
            if (
                decision.title is not None
                and len(text.split()) < 12
                and not _is_about(display, decision.title)
            ):
                title, title_line = decision.title, text
                break
    excerpt = _text(f"{name_line} {title_line}")[:MAX_EXCERPT_CHARS]
    return display, title, excerpt


def _card_channels(
    card: Tag, company_domain: str, counters: PageCounters, raw: _Raw, *, itemprops: bool = False
) -> None:
    protected = is_protected_email_markup(str(card))
    emails: list[tuple[str, ChannelOrigin]] = []
    for anchor in card.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if href.lower().startswith("mailto:"):
            emails.append((href[7:].split("?", 1)[0], ChannelOrigin.PAGE_MAILTO))
        elif href.lower().startswith(("http://", "https://")):
            _profile(href, ChannelOrigin.PAGE_LINK, raw.channels)
    if itemprops:
        for tag in card.find_all(True, attrs={"itemprop": "email"}):
            value = str(tag.get("content") or tag.get_text(" "))
            emails.append((value.removeprefix("mailto:"), ChannelOrigin.PAGE_TEXT))
    for match in _EMAIL_TEXT.findall(card.get_text(" ")):
        emails.append((match, ChannelOrigin.PAGE_TEXT))
    if protected:
        counters.channels_refused_protected += 1
        return
    for value, origin in emails:
        _classify_email(
            value, origin, company_domain, counters, person=raw.channels, company=raw.company
        )


def _from_cards(
    soup: BeautifulSoup,
    company_domain: str,
    aliases: Collection[str],
    counters: PageCounters,
    limits: ExtractionLimits,
) -> list[_Raw]:
    raws: list[_Raw] = []
    for parent in soup.find_all(True):
        groups: dict[tuple[str, tuple[str, ...]], list[Tag]] = {}
        for child in parent.find_all(True, recursive=False):
            signature = (child.name, tuple(sorted(child.get("class") or [])))
            groups.setdefault(signature, []).append(child)
        for members in groups.values():
            if len(members) < 2:
                continue
            parsed = [(card, _parse_card(card, aliases, counters, limits)) for card in members]
            accepted = [(card, found) for card, found in parsed if found is not None]
            # Two or more cards, and at least two of them carrying a real
            # role title: a product or feature grid with name-like headings
            # does not qualify.
            if len(accepted) < 2:
                continue
            kind = _section_kind(members[0])
            if kind is None:
                continue
            titled = [found for _, found in accepted if found[1] and names_a_role(found[1])]
            if kind is AffiliationKind.STAFF and len(titled) < 2:
                continue  # board/advisor sets are named by their heading instead
            counters.card_sets += 1
            for card, (display, title, excerpt) in accepted:
                raw = _Raw(display, kind, title, ExtractionMethod.REPEATED_CARD, excerpt)
                _card_channels(card, company_domain, counters, raw)
                raws.append(raw)
    known = {name_key(raw.name) for raw in raws}
    listed = [r for r in _from_lines(soup, aliases) if name_key(r.name) not in known]
    counters.card_sets += bool(listed)
    raws += listed
    _unattributed(soup, raws, company_domain, counters)
    return raws


def _from_lines(soup: BeautifulSoup, aliases: Collection[str]) -> list[_Raw]:
    """Names each followed at once by a role title, where every name is in the
    same kind of element: a team page that is not built of cards. Two or more
    are needed."""
    lines = list(_lines(soup.body or soup))
    found: dict[tuple[str, tuple[str, ...]], list[tuple[Tag, str, str, str]]] = {}
    for (text, parent), (after, _) in zip(lines, lines[1:], strict=False):
        display = _is_name_line(text, aliases)
        if display is None or parent.name in ("a", "button", "option", "label"):
            continue
        title = accept_title(after).title
        if title is None or len(title.split()) > MAX_LINE_TITLE_WORDS or not names_a_role(title):
            continue
        if _is_about(display, title):
            continue
        shape = (parent.name, tuple(sorted(parent.get("class") or [])))
        found.setdefault(shape, []).append((parent, display, title, _text(f"{text} {after}")))
    raws: list[_Raw] = []
    for people in found.values():
        if len({display for _, display, _, _ in people}) < 2:
            continue
        kept = [(_section_kind(tag), name, title, said) for tag, name, title, said in people]
        raws += [
            _Raw(name, kind, title, ExtractionMethod.REPEATED_CARD, said[:MAX_EXCERPT_CHARS])
            for kind, name, title, said in kept
            if kind is not None
        ]
    return raws


def _unattributed(
    soup: BeautifulSoup, raws: list[_Raw], company_domain: str, counters: PageCounters
) -> None:
    """Count personal company-domain addresses that sit outside every
    accepted card: they are never attached to anyone."""
    attached = {channel.value_key for raw in raws for channel in raw.channels}
    attached |= {channel.value_key for raw in raws for channel in raw.company}
    seen: set[str] = set()
    for match in _EMAIL_TEXT.findall(soup.get_text(" ")):
        decision = classify_email(match, company_domain=company_domain)
        key = decision.value_key
        if key and key not in attached and key not in seen:
            seen.add(key)
            if decision.subject is ChannelSubject.PERSON:
                counters.channels_unattributed += 1


def _dedupe(raws: list[_Raw]) -> list[_Raw]:
    """One observation per (name, title) per page, the first method winning
    (JSON-LD, then microdata, then cards); channels are merged."""
    kept: dict[tuple[str, str], _Raw] = {}
    for raw in raws:
        key = (name_key(raw.name), title_key(raw.title) if raw.title else "")
        if key not in kept:
            kept[key] = raw
            continue
        first = kept[key]
        for source, target in ((raw.channels, first.channels), (raw.company, first.company)):
            known = {(c.kind, c.value_key) for c in target}
            target.extend(c for c in source if (c.kind, c.value_key) not in known)
    return list(kept.values())


def _finish(
    raws: list[_Raw], page_url: str, counters: PageCounters, *, truncated: bool, limit: bool
) -> PageExtraction:
    entries: list[tuple[str, ...]] = []
    for raw in raws:
        channel_keys = sorted(f"{c.kind.value}:{c.value_key}" for c in raw.channels)
        title_part = title_key(raw.title) if raw.title else "-"
        entries.append((name_key(raw.name), raw.kind.value, title_part, *channel_keys))
    company_seen: dict[tuple[ChannelKind, str], _Channel] = {}
    for raw in raws:
        for channel in raw.company:
            company_seen.setdefault((channel.kind, channel.value_key), channel)
    entries += [("company", kind.value, key) for kind, key in sorted(company_seen)]
    revision = revision_hash(entries)

    if truncated:
        state = PageCompleteness.TRUNCATED
    elif raws and (counters.card_sets > 0 or counters.structured_people > 0):
        state = PageCompleteness.CONFIDENT
    elif counters.names_rejected or counters.titles_rejected:
        state = PageCompleteness.ZERO_ACCEPTED
    else:
        state = PageCompleteness.UNSUPPORTED_LAYOUT
    candidates: list[PersonCandidate] = []
    for raw in raws:
        evidence = EvidenceRef(
            page_url=page_url,
            revision_hash=revision,
            method=raw.method,
            extractor_version=PEOPLE_EXTRACTOR_VERSION,
            excerpt=raw.excerpt,
        )
        channels = tuple(
            ChannelCandidate(c.kind, c.value, c.value_key, c.origin, evidence)
            for c in dict(((c.kind, c.value_key), c) for c in raw.channels).values()
        )
        candidates.append(PersonCandidate(raw.name, raw.kind, raw.title, evidence, channels))

    company: list[ObservedChannel] = []
    for (kind, key), channel in sorted(company_seen.items(), key=lambda item: item[0][1]):
        owner = next(raw for raw in raws if any(c.value_key == key for c in raw.company))
        company.append(
            ObservedChannel(
                subject=ChannelSubject.COMPANY,
                kind=kind,
                value=channel.value,
                value_key=key,
                origin=channel.origin,
                evidence=(
                    EvidenceRef(
                        page_url, revision, owner.method, PEOPLE_EXTRACTOR_VERSION, owner.excerpt
                    ),
                ),
            )
        )
    return PageExtraction(
        page_url=page_url,
        revision_hash=revision,
        state=state,
        candidates=tuple(candidates),
        company_channels=tuple(company),
        listed_name_keys=frozenset(name_key(raw.name) for raw in raws),
        counters=counters,
        limit_hit=limit,
    )


def page_host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()
