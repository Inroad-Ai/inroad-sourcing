"""The research dossier contract shared with inroad-api. The same fixture
lives in inroad-api/tests/contract/; each repo checks it against its own
models. Here: the producer's schema must describe the fixture exactly - every
key the consumer reads exists, and nothing the producer sends is missing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.domain.research_dossier import DOSSIER_SCHEMA_VERSION, CoverageStatus, JobAvailability
from app.schemas.research_dossier import CompanyResearchDossier

FIXTURE = Path(__file__).parent / "contract" / "research_dossier_v2.json"
API_COPY = Path(__file__).resolve().parents[2] / "inroad-api" / "tests" / "contract" / FIXTURE.name


def _keys(value, prefix=""):
    if isinstance(value, dict):
        out = set()
        for key, item in value.items():
            name = f"{prefix}.{key}" if prefix else key
            out.add(name)
            out |= _keys(item, name)
        return out
    if isinstance(value, list):
        return set().union(*(_keys(item, f"{prefix}[]") for item in value)) if value else set()
    return set()


def test_the_schema_round_trips_the_contract_fixture():
    raw = json.loads(FIXTURE.read_text())
    dossier = CompanyResearchDossier.model_validate(raw)
    dumped = json.loads(dossier.model_dump_json())
    assert dossier.schema_version == DOSSIER_SCHEMA_VERSION
    # Coverage maps are keyed by category; compare their entry shapes only.
    assert _keys(dumped) == _keys(raw)


def test_the_fixture_uses_only_defined_states():
    raw = json.loads(FIXTURE.read_text())
    assert {c["status"] for c in raw["coverage"].values()} <= {s.value for s in CoverageStatus}
    assert {o["availability"] for o in raw["hiring"]["openings"]} <= {
        a.value for a in JobAvailability
    }


def test_the_consumer_holds_the_same_fixture():
    if not API_COPY.exists():
        pytest.skip("inroad-api is not checked out next to this repo")
    assert json.loads(API_COPY.read_text()) == json.loads(FIXTURE.read_text())
