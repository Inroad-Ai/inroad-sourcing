"""Hacker News "Who is hiring?" parsing. Pure: nothing here fetches, and no
link in a post is ever requested from here.

Input is the official API's item JSON
(`https://hacker-news.firebaseio.com/v0/item/<id>.json`). Only the monthly
thread `whoishiring` posts is a source; its sibling "Who wants to be
hired?" is people describing themselves and is never read. A post is a live
top-level comment of that thread, and its first line is the header posters
write as `Company | Role | Location | ...`.

A post says who claims to be hiring; it never says which domain that
company owns. Matching a post to a domain is a separate, evidenced step."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from app.ats.detector import detect_board
from app.discovery.url_normalizer import normalize, resolve
from app.domain.job_board import BoardRef
from app.domain.signal_identity import MAX_MENTION_LINKS, Mention, MentionLink
from app.domain.signals import MAX_EXCERPT_CHARS
from app.signals.text import collapse, html_to_text, parse_fragment, truncate

HN_API_HOST = "hacker-news.firebaseio.com"
HN_API = f"https://{HN_API_HOST}/v0"
HN_SITE_HOST = "news.ycombinator.com"
HIRING_THREAD_AUTHOR = "whoishiring"
# A post is a few KB; the cap only stops a hostile or broken response.
MAX_ITEM_BYTES = 256 * 1024
MAX_LINKS_PER_POST = MAX_MENTION_LINKS
MAX_COMPANY_CHARS = 80
MAX_COMPANY_WORDS = 8

# English names on purpose: calendar.month_name follows the process locale.
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_HIRING_TITLE = re.compile(r"^Ask HN: Who is hiring\? \((?P<month>[A-Z][a-z]+) (?P<year>\d{4})\)$")
# Em and en dashes separate fields only when a header has no pipe, and only
# with spaces around them. A plain hyphen never does: in real threads it
# split as many sentences ("Please normalize 4DWW - ...") as headers.
_DASH_SEPARATOR = re.compile(r"\s+[—–]\s+")
# A first field that is a role, a work mode, a location list or a sentence
# about hiring, seen in real threads ("Lead SWE | ...", "Remote (US) | ...",
# "Cologne, Germany | ..."). Refusing a real name costs a post; accepting a
# role as a company name would cost a wrong match.
_NOT_A_COMPANY = re.compile(
    r"\b(hiring|engineers?|developers?|swe|sre|designers?|scientists?|startup"
    r"|remote|onsite|on-site|hybrid)\b|,",
    re.IGNORECASE,
)
# Stops at parentheses so "Acme (https://acme.com)" keeps its closing one.
_URL = re.compile(r"https?://[^\s()]+", re.IGNORECASE)
_TRAILING_PARENTHETICAL = re.compile(r"\s*\([^()]*\)\s*$")
_FIELD_DECORATION = " *_\"'"


class HnParseError(Exception):
    pass


class PostParseStatus(StrEnum):
    PARSED = "parsed"
    NO_HEADER = "no_header"  # no `|` (or spaced dash) separated header line
    NO_COMPANY = "no_company"  # a header, but its first field is not a usable name


@dataclass(frozen=True)
class HnItem:
    id: int
    type: str | None
    by: str | None
    time: datetime | None
    title: str | None
    text: str | None
    parent: int | None
    kids: tuple[int, ...]
    deleted: bool
    dead: bool

    @property
    def is_live(self) -> bool:
        return not self.deleted and not self.dead


@dataclass(frozen=True)
class HnLink:
    url: str
    host: str
    board: BoardRef | None


@dataclass(frozen=True)
class HnPost:
    item_id: int
    thread_id: int
    posted_at: datetime | None
    status: PostParseStatus
    header: str  # first line as plain text, at most MAX_EXCERPT_CHARS
    company_name: str | None
    header_fields: tuple[str, ...]  # the fields after the company, as written
    links: tuple[HnLink, ...]  # from the whole post, never fetched


def item_url(item_id: int) -> str:
    return f"{HN_API}/item/{item_id}.json"


def user_url(username: str) -> str:
    return f"{HN_API}/user/{username}.json"


def parse_submissions(body: bytes, *, username: str) -> tuple[int, ...]:
    """The ids a user submitted, newest first as the API lists them."""
    payload = _json_object(body)
    if payload is None or payload.get("id") != username:
        raise HnParseError("not the expected user")
    return _item_ids(payload.get("submitted", []), "submitted")


def parse_item(body: bytes) -> HnItem | None:
    """None when the API answers `null`, which it does for an unknown id."""
    payload = _json_object(body)
    if payload is None:
        return None
    item_id = _positive_int(payload.get("id"))
    if item_id is None:
        raise HnParseError("no item id")
    kids = _item_ids(payload.get("kids", []), "kids")
    return HnItem(
        id=item_id,
        type=_text_field(payload.get("type")),
        by=_text_field(payload.get("by")),
        time=_unix_time(payload.get("time")),
        title=_text_field(payload.get("title")),
        text=_text_field(payload.get("text")),
        parent=_positive_int(payload.get("parent")),
        kids=kids,
        deleted=payload.get("deleted") is True,
        dead=payload.get("dead") is True,
    )


def hiring_thread_month(item: HnItem) -> date | None:
    """The month a live "Who is hiring?" thread is for, or None for any
    other item - including "Who wants to be hired?"."""
    if item.type != "story" or item.by != HIRING_THREAD_AUTHOR or not item.is_live:
        return None
    match = _HIRING_TITLE.match(item.title or "")
    if match is None or match["month"] not in _MONTHS:
        return None
    return date(int(match["year"]), _MONTHS.index(match["month"]) + 1, 1)


def parse_post(item: HnItem, *, thread_id: int) -> HnPost | None:
    """None unless `item` is a live top-level comment of `thread_id`.
    Replies are discussion about a post, not posts."""
    if item.type != "comment" or item.parent != thread_id or not item.is_live or not item.text:
        return None
    header = _header_line(item.text)
    fields = _header_fields(header)
    company = _company_name(fields[0]) if fields else None
    if not fields:
        status = PostParseStatus.NO_HEADER
    elif company is None:
        status = PostParseStatus.NO_COMPANY
    else:
        status = PostParseStatus.PARSED
    return HnPost(
        item_id=item.id,
        thread_id=thread_id,
        posted_at=item.time,
        status=status,
        header=truncate(header, MAX_EXCERPT_CHARS)[0],
        company_name=company,
        header_fields=tuple(fields[1:]),
        links=_links(item.text),
    )


def mention_of(post: HnPost) -> Mention | None:
    """The company a parsed post names, with its links; None when the post
    names no company."""
    if post.company_name is None:
        return None
    return Mention(
        name=post.company_name,
        links=tuple(
            MentionLink(
                url=link.url,
                host=link.host,
                board_provider=link.board.provider.value if link.board else None,
                board_token=link.board.token if link.board else None,
            )
            for link in post.links
        ),
    )


def _header_line(text: str) -> str:
    first_paragraph = text.split("<p>", 1)[0]
    return html_to_text(first_paragraph.split("\n", 1)[0])


def _header_fields(header: str) -> list[str]:
    """The header's fields, or [] when it has fewer than two: a post that
    opens with a sentence has no header to read a company from."""
    parts = header.split("|") if "|" in header else _DASH_SEPARATOR.split(header)
    fields = [collapse(part).strip(_FIELD_DECORATION) for part in parts]
    fields = [field for field in fields if field]
    return fields if len(fields) >= 2 else []


def _company_name(field: str) -> str | None:
    name = _URL.sub(" ", field)
    # "Acme (YC W24)", "Acme (Series B)", "Acme (https://acme.com)".
    while (stripped := _TRAILING_PARENTHETICAL.sub("", name)) != name:
        name = stripped
    name = collapse(name).strip(_FIELD_DECORATION)
    if (
        not name
        or not name[0].isalnum()
        or len(name) > MAX_COMPANY_CHARS
        or len(name.split()) > MAX_COMPANY_WORDS
        or not any(ch.isalpha() for ch in name)
        or _NOT_A_COMPANY.search(name)
    ):
        return None
    return name


def _links(text: str) -> tuple[HnLink, ...]:
    links: dict[str, HnLink] = {}
    for anchor in parse_fragment(text).find_all("a", href=True):
        link = _link(str(anchor["href"]))
        if link is not None and link.url not in links:
            links[link.url] = link
        if len(links) == MAX_LINKS_PER_POST:
            break
    return tuple(links.values())


def _link(href: str) -> HnLink | None:
    try:
        url = resolve(f"https://{HN_SITE_HOST}/", href.strip())
        parts = urlsplit(url)
        canonical = normalize(url)
    except ValueError:  # an unbalanced IPv6 bracket or a bad port: skip the link
        return None
    host = (parts.hostname or "").lower()
    # A link back to HN is a reference to another item, never a company.
    if parts.scheme.lower() not in ("http", "https") or not host or host == HN_SITE_HOST:
        return None
    return HnLink(url=canonical, host=host, board=detect_board(canonical))


def _json_object(body: bytes) -> dict[str, Any] | None:
    """The body's JSON object, or None for the API's `null`."""
    if len(body) > MAX_ITEM_BYTES:
        raise HnParseError("response too large")
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise HnParseError("not JSON") from exc
    if payload is not None and not isinstance(payload, dict):
        raise HnParseError("not an object")
    return payload


def _item_ids(value: Any, name: str) -> tuple[int, ...]:
    if not isinstance(value, list) or any(_positive_int(item) is None for item in value):
        raise HnParseError(f"{name} is not a list of item ids")
    return tuple(value)


def _positive_int(value: Any) -> int | None:
    # bool is an int subclass; `true` is never an id.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _text_field(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _unix_time(value: Any) -> datetime | None:
    seconds = _positive_int(value)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
