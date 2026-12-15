"""A customer's web page as text: its title, its own description and its
lines, and the links to its about, contact and join pages. Pure: no network, no model."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from app.ats.normalize import html_to_text
from app.pipelines.founder_customers.shared.page_links import contact_link, join_link

MAX_PAGE_CHARS = 20_000
# Less than this is a page that needs a browser, or an empty one.
MIN_TEXT_CHARS = 200
# The second page worth reading, best first: what the business says it is,
# then what it offers, then how big it is.
_SECOND_PAGES = (
    re.compile(r"\babout\b|who[-_ ]we[-_ ]are|our[-_ ]story", re.IGNORECASE),
    re.compile(r"\b(services|menus?|programs|courses|products|solutions)\b", re.IGNORECASE),
    re.compile(r"\b(team|staff|locations|branches|campuses|company)\b", re.IGNORECASE),
)
# Dropped before reading: none of it is written for a visitor.
_NOT_TEXT = ("head", "script", "style", "noscript", "svg", "template", "iframe")
_INLINE = ("a", "span", "button", "label", "td", "th", "option")
_TAG = re.compile(r"<[^>]{0,200}>")
_MARKDOWN_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_MARKDOWN_MARKS = re.compile(r"^[#>*\-\s]+|[*_`]{1,3}", re.MULTILINE)


@dataclass(frozen=True)
class PageText:
    url: str
    title: str = ""
    description: str = ""
    site_name: str = ""
    text: str = ""
    # Links off the page, for the contact step.
    contact_url: str = ""
    join_url: str = ""

    @property
    def is_thin(self) -> bool:
        return len(self.description) + len(self.text) < MIN_TEXT_CHARS


def _line(value: object) -> str:
    return " ".join(str(value or "").split())


def from_html(html: str, url: str) -> PageText:
    soup = BeautifulSoup(html, "html.parser")

    def meta(key: str, value: str) -> str:
        tag = soup.find("meta", attrs={key: value})
        return _line(_TAG.sub(" ", str(tag.get("content") or ""))) if tag is not None else ""

    title = _line(soup.title.string) if soup.title else ""
    description = meta("name", "description") or meta("property", "og:description")
    site_name = meta("property", "og:site_name")
    contact, join = contact_link(soup, url), join_link(soup, url)
    for tag in soup.find_all(_NOT_TEXT):
        tag.decompose()
    for tag in soup.find_all(_INLINE):
        tag.insert_after(" ")  # a menu's links are separate words, not one
    text = html_to_text(str(soup), max_chars=MAX_PAGE_CHARS) or ""
    return PageText(url, title, description, site_name, text, contact, join)


def from_markdown(markdown: str, url: str) -> PageText:
    text = _MARKDOWN_LINK.sub(r"\1", _MARKDOWN_IMAGE.sub("", markdown))
    lines = (_line(line) for line in _MARKDOWN_MARKS.sub("", text).splitlines())
    return PageText(url=url, text="\n".join(x for x in lines if x)[:MAX_PAGE_CHARS])


def second_page(html: str, page_url: str) -> str | None:
    """The page after the home page that says most about the business, on the
    same host only."""
    host = (urlsplit(page_url).hostname or "").removeprefix("www.")
    links: list[tuple[str, str]] = []
    for tag in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        url = urljoin(page_url, str(tag["href"])).split("#", 1)[0]
        parts = urlsplit(url)
        same_host = (parts.hostname or "").removeprefix("www.") == host
        if same_host and parts.scheme in ("http", "https") and parts.path.strip("/"):
            links.append((f"{parts.path} {_line(tag.get_text())[:60]}", url))
    for wanted in _SECOND_PAGES:
        for words, url in links:
            if wanted.search(words):
                return url
    return None
