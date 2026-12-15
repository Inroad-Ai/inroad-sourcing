"""Helpers shared by the open-data source parsers. Pure."""

from __future__ import annotations

import csv
import io
import json
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import IO, Any

from app.domain.open_sources import OpenSourceParseError
from app.domain.register_discovery import company_host


def load_json(body: bytes, what: str) -> Any:
    try:
        return json.loads(body)
    except ValueError as exc:
        raise OpenSourceParseError(f"unexpected {what} body") from exc


def dig(obj: Any, *path: str) -> Any:
    """obj[path[0]][path[1]]..., or None as soon as a step is missing."""
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def text(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def parse_day(value: Any) -> date | None:
    """ISO dates and datetimes ('2026-12-09', '2026-12-09T22:19:38Z') and
    day-first dates ('09.12.2026'). Anything else is None."""
    raw = text(value)
    if not raw:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        pass
    try:
        return datetime.strptime(raw[:10], "%d.%m.%Y").date()
    except ValueError:
        return None


def within(day: date | None, today: date, days: int) -> bool:
    return day is not None and today - timedelta(days=days) <= day <= today


def site(url: Any) -> str | None:
    """A company website from a source-provided URL, normalised; never guessed."""
    raw = text(url)
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw
    return company_host(raw)


def name_key(name: str) -> str:
    return " ".join(name.lower().split())


@contextmanager
def _csv_reader(
    stream: IO[str], delimiter: str, required: frozenset[str], what: str
) -> Iterator[csv.DictReader]:
    reader = csv.DictReader(stream, delimiter=delimiter)
    # fieldnames is None only for an empty file, which just has no rows.
    if reader.fieldnames is not None and not required <= set(reader.fieldnames):
        raise OpenSourceParseError(f"unexpected {what} columns")
    yield reader


@contextmanager
def zip_csv(
    body: bytes, suffix: str, what: str, delimiter: str, required: frozenset[str] = frozenset()
) -> Iterator[csv.DictReader]:
    """The rows of the first member of a zip ending in `suffix`, read one at a
    time straight off the decompressor: the unzipped bytes, the decoded text
    and the full list of rows never exist, so memory stays flat however big
    the file. Use as `with zip_csv(...) as rows: for row in rows: ...`."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
        member = next(n for n in archive.namelist() if n.lower().endswith(suffix))
        raw = archive.open(member)
    except (zipfile.BadZipFile, StopIteration, KeyError) as exc:
        raise OpenSourceParseError(f"unexpected {what} archive") from exc
    with (
        raw,
        io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace", newline="") as stream,
        _csv_reader(stream, delimiter, required, what) as reader,
    ):
        try:
            yield reader
        except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
            raise OpenSourceParseError(f"unexpected {what} archive") from exc


@contextmanager
def csv_body(
    body: bytes, delimiter: str, what: str, required: frozenset[str] = frozenset()
) -> Iterator[csv.DictReader]:
    """The same for a plain, unzipped CSV body."""
    with (
        io.TextIOWrapper(
            io.BytesIO(body), encoding="utf-8-sig", errors="replace", newline=""
        ) as stream,
        _csv_reader(stream, delimiter, required, what) as reader,
    ):
        yield reader
