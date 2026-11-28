"""Dutch IND public register of recognised sponsors (work category). The page
is one HTML table of organisation name and KVK (Chamber of Commerce) number.
Pure: parses the page text."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

IND_HOST = "ind.nl"
WORK_REGISTER_URL = (
    f"https://{IND_HOST}/en/public-register-recognised-sponsors/public-register-work"
)

_KVK = re.compile(r"\d{8}")


class IndParseError(Exception):
    pass


@dataclass(frozen=True)
class IndSponsor:
    name: str
    kvk_number: str
    category: str = "Work"


class _RowParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.header_seen = False
        self.rows: list[tuple[str, str]] = []
        self._cell: str | None = None
        self._cells: list[str] = []
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._cells = []
        elif tag in ("th", "td"):
            self._cell, self._buf = tag, []

    def handle_data(self, data: str) -> None:
        if self._cell:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("th", "td") and self._cell:
            self._cells.append(" ".join("".join(self._buf).split()))
            self._cell = None
        elif tag == "tr" and len(self._cells) == 2:
            name, number = self._cells
            if name.lower() == "organisation":
                self.header_seen = True
            else:
                self.rows.append((name, number))


def parse_sponsor_list(text: str) -> list[IndSponsor]:
    parser = _RowParser()
    parser.feed(text)
    if not parser.header_seen:
        raise IndParseError("sponsor table not found")
    seen: set[str] = set()
    out: list[IndSponsor] = []
    for name, number in parser.rows:
        # Rows without a valid KVK number or name are skipped, not guessed.
        if not name or not _KVK.fullmatch(number) or number in seen:
            continue
        seen.add(number)
        out.append(IndSponsor(name=name, kvk_number=number))
    return out
