"""Singapore ACRA entities, from data.gov.sg open data. Pure: builds the
URL and parses the JSON body."""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlencode

DATA_GOV_SG_HOST = "data.gov.sg"
ENTITIES_RESOURCE_ID = "d_3f960c10fed6145404ca7b821f263b87"
SEARCH_URL = f"https://{DATA_GOV_SG_HOST}/api/action/datastore_search"
ACTIVE_STATUS = "registered"

TECH_QUERIES = ("software", "technology", "digital", "data", "cyber", "robotics", "AI")


class AcraParseError(Exception):
    pass


@dataclass(frozen=True)
class AcraEntity:
    uen: str
    entity_name: str
    entity_type: str | None
    status: str | None


def build_search_url(query: str, limit: int, offset: int = 0) -> str:
    params = {
        "resource_id": ENTITIES_RESOURCE_ID,
        "q": query,
        "limit": limit,
        "offset": offset,
    }
    return f"{SEARCH_URL}?{urlencode(params)}"


def is_active(entity: AcraEntity) -> bool:
    return (entity.status or "").strip().lower() == ACTIVE_STATUS


def parse_entities(body: bytes) -> list[AcraEntity]:
    try:
        records = json.loads(body)["result"]["records"]
    except (ValueError, KeyError, TypeError) as exc:
        raise AcraParseError("unexpected ACRA body") from exc
    if not isinstance(records, list):
        raise AcraParseError("unexpected ACRA body")
    out: list[AcraEntity] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        uen = str(rec.get("uen") or "").strip()
        name = str(rec.get("entity_name") or "").strip()
        if not uen or not name:
            continue
        out.append(
            AcraEntity(
                uen=uen,
                entity_name=name,
                entity_type=rec.get("entity_type_desc"),
                status=rec.get("uen_status_desc"),
            )
        )
    return out
