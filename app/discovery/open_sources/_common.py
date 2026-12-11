"""Helpers shared by the open-data source parsers. Pure."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from datetime import date, datetime, timedelta
from typing import Any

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


def read_zip_member(body: bytes, suffix: str, what: str) -> str:
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
        member = next(n for n in archive.namelist() if n.lower().endswith(suffix))
        return archive.read(member).decode("utf-8-sig", errors="replace")
    except (zipfile.BadZipFile, StopIteration, KeyError) as exc:
        raise OpenSourceParseError(f"unexpected {what} archive") from exc


def csv_rows(content: str, delimiter: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(content), delimiter=delimiter))
