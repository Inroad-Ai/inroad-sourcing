"""Canada federal corporations (Corporations Canada open data). ISED has no
search API, only bulk CSVs; the active-corporations CSV is read whole and
filtered by name. Pure: parses the CSV text."""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from dataclasses import dataclass

# Open Canada's published file (CBCA corporations, English, active only).
ISED_HOST = "d4bf66bykfyaf.cloudfront.net"
ACTIVE_CBCA_URL = f"https://{ISED_HOST}/corporations-active-cbca-en.csv"


class CanadaParseError(Exception):
    pass


@dataclass(frozen=True)
class CanadaCorporation:
    corporation_number: str
    corporation_name: str
    status: str | None
    jurisdiction: str | None  # province or territory


def parse_corporations(
    body: bytes, name_filter: Callable[[str], bool] | None = None
) -> list[CanadaCorporation]:
    reader = csv.DictReader(io.StringIO(body.decode("utf-8-sig", errors="replace")))
    fields = set(reader.fieldnames or [])
    if not {"Corporation number", "Corporate name - form 1"} <= fields:
        raise CanadaParseError("unexpected corporations CSV header")
    out: list[CanadaCorporation] = []
    for row in reader:
        number = (row.get("Corporation number") or "").strip()
        name = (row.get("Corporate name - form 1") or "").strip()
        if not number or not name or (name_filter and not name_filter(name)):
            continue
        out.append(
            CanadaCorporation(
                corporation_number=number,
                corporation_name=name,
                status=(row.get("Status") or "").strip() or None,
                jurisdiction=(row.get("Province/territory") or "").strip() or None,
            )
        )
    return out
