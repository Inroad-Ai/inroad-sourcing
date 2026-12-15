"""The links on a page that let someone reach its owner: a contact page on
the same site, and a link to join a group. Pure."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

# Invite links say "join" by themselves, whatever their text is.
_INVITE = re.compile(
    r"^https://(discord\.gg/|(www\.)?discord\.com/invite/|join\.slack\.com/|"
    r"[\w-]+\.slack\.com/join/|"
    # A Telegram group, not the button that shares this page.
    r"t\.me/(?!(share|iv)\b)|chat\.whatsapp\.com/|"
    # A Meetup group, not one of its events or the site's own pages.
    r"(www\.)?meetup\.com/(?!(find|login|topics|cities|apps|blog)\b)(pro/)?[\w-]+/?(\?|$))",
    re.IGNORECASE,
)
_JOIN_TEXT = re.compile(
    r"^(join( us| now| the (community|group|discord|slack|club))?|become a member|"
    r"membership|sign up to join)$",
    re.IGNORECASE,
)
_CONTACT_PATH = re.compile(
    r"^/([a-z]{2}(-[a-z]{2})?/)?(contact([-_]?us)?|get[-_]in[-_]touch)(\.\w{3,5})?/?$",
    re.IGNORECASE,
)
_CONTACT_TEXT = re.compile(r"^(contact( us)?|get in touch)$", re.IGNORECASE)
MAX_LINK_CHARS = 500


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _links(soup: BeautifulSoup, page_url: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for tag in soup.find_all("a", href=True):
        try:
            url = urljoin(page_url, str(tag["href"]).strip()).split("#", 1)[0]
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme in ("http", "https") and parts.hostname and len(url) <= MAX_LINK_CHARS:
            found.append((" ".join(tag.get_text(" ").split()), url))
    return found


def links_out(soup: BeautifulSoup, page_url: str) -> list[str]:
    """Every link to another website."""
    return list(
        dict.fromkeys(url for _, url in _links(soup, page_url) if _host(url) != _host(page_url))
    )


def contact_link(soup: BeautifulSoup, page_url: str) -> str:
    """The site's own contact page, or "". A clear path wins over link text."""
    same_site = [
        (text, url)
        for text, url in _links(soup, page_url)
        if _host(url) == _host(page_url)
        and urlsplit(url).path.strip("/")
        # Cloudflare's stand-in for a hidden email address opens nothing.
        and not urlsplit(url).path.startswith("/cdn-cgi/")
    ]
    for _, url in same_site:
        if _CONTACT_PATH.match(urlsplit(url).path):
            return url
    return next((url for text, url in same_site if _CONTACT_TEXT.match(text)), "")


def join_link(soup: BeautifulSoup, page_url: str) -> str:
    """Where to join the group whose page this is, or ""."""
    links = _links(soup, page_url)
    for _, url in links:
        if _INVITE.match(url) and _host(url) != _host(page_url):
            return url
    for text, url in links:
        if _JOIN_TEXT.match(text) and _host(url) == _host(page_url):
            return url
    return ""
