"""Reads one public page for the agents: from the pool when read within a week,
else with our own fetcher (robots.txt first), rendered by Olostep only when the
page needs a browser. A refusal is never worked around."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import web_pool as pool_db
from app.services.own_pages import OwnPage

FRESH_FOR = timedelta(days=7)
MAX_TEXT_CHARS = 20_000
MAX_TITLE_CHARS = 300
# Below this an HTML page is drawn by JavaScript (as in app/crawl/source_gaps.py).
_THIN_CHARS = 200
_NOISE = ("script", "style", "noscript", "svg", "nav", "footer", "form", "iframe")


class Fetch(Protocol):
    async def read(self, url: str) -> OwnPage: ...


class Render(Protocol):
    async def read(self, url: str) -> str | None: ...


@dataclass(frozen=True)
class Page:
    url: str
    title: str | None
    text: str
    # read, refused or failed
    outcome: str = "read"
    cached: bool = False


async def read(db: AsyncSession, url: str, *, own: Fetch, rendered: Render | None) -> Page:
    held = await pool_db.get_page(db, url)
    if held and datetime.now(UTC) - held.read_at < FRESH_FOR:
        return Page(url, held.title, held.text, cached=True)
    page = await own.read(url)
    if page.outcome != "read" or page.html is None:
        return Page(url, None, "", outcome=page.outcome)
    title, text = _clean(page.html)
    if len(text) < _THIN_CHARS and rendered is not None:
        text = (await rendered.read(url) or "").strip() or text
    text = text[:MAX_TEXT_CHARS]
    if text:
        await pool_db.upsert_page(
            db,
            url=url,
            domain=(urlsplit(url).hostname or "").removeprefix("www."),
            title=title,
            text=text,
            read_at=datetime.now(UTC),
        )
        await db.commit()
    return Page(url, title, text)


def _clean(html: str) -> tuple[str | None, str]:
    soup = BeautifulSoup(html, "html.parser")
    title = (
        soup.title.string.strip()[:MAX_TITLE_CHARS] if soup.title and soup.title.string else None
    )
    for tag in soup.find_all(_NOISE):
        tag.decompose()
    lines = (line.strip() for line in soup.get_text("\n").splitlines())
    return title, "\n".join(line for line in lines if line)
