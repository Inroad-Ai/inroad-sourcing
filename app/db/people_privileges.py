"""The database privileges the people tables are designed for (D16, gate
P2), as the exact statements a deployment runs. The migration creates no
roles and grants nothing - it only revokes EXECUTE on the definer functions
from PUBLIC. Tests apply these same statements to throwaway roles to prove
the boundary.

- runtime (the application): read and write observations, no DELETE and no
  TRUNCATE anywhere, read-only on the suppression ledger and erasure
  requests, no EXECUTE on any definer function.
- retention (the scheduled purge): EXECUTE on people_purge and
  people_retention_overdue only - no table privilege at all.
- operator (privacy requests): EXECUTE on the erasure functions and
  people_retention_overdue, and SELECT on erasure requests for audit."""

from __future__ import annotations

import re

SCHEMA = "sourcing"

OBSERVATION_TABLES = (
    "people_runs",
    "people_collection_states",
    "people_provider_attempts",
    "people_pages",
    "people_page_revisions",
    "persons",
    "person_affiliations",
    "person_roles",
    "contact_channels",
    "people_evidence",
    "person_listing_absences",
)
# Append-only evidence the runtime may add but never change (D20).
INSERT_ONLY_TABLES = ("people_page_observations",)
LEDGER_TABLES = ("people_suppressions", "people_erasure_requests")
PEOPLE_TABLES = OBSERVATION_TABLES + INSERT_ONLY_TABLES + LEDGER_TABLES

PURGE_FUNCTIONS = ("people_purge(integer)", "people_retention_overdue()")
ERASURE_FUNCTIONS = (
    "people_erase_register(uuid, text)",
    "people_erase_preview(text[], text[], text[])",
    "people_erase(uuid, text, text[], text[], text[], text[], integer[], uuid[], boolean[])",
    "people_retention_overdue()",
)
DEFINER_FUNCTIONS = (
    "people_purge(integer)",
    "people_retention_overdue()",
    "people_erase_register(uuid, text)",
    "people_erase_preview(text[], text[], text[])",
    "people_erase(uuid, text, text[], text[], text[], text[], integer[], uuid[], boolean[])",
)

_ROLE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _role(name: str) -> str:
    if not _ROLE.match(name):
        raise ValueError("role names are lowercase identifiers")
    return name


def _tables(names: tuple[str, ...]) -> str:
    return ", ".join(f"{SCHEMA}.{name}" for name in names)


def runtime_grants(role: str) -> list[str]:
    role = _role(role)
    return [
        f"GRANT USAGE ON SCHEMA {SCHEMA} TO {role}",
        f"GRANT SELECT, INSERT, UPDATE ON {_tables(OBSERVATION_TABLES)} TO {role}",
        f"GRANT SELECT, INSERT ON {_tables(INSERT_ONLY_TABLES)} TO {role}",
        f"GRANT SELECT ON {_tables(LEDGER_TABLES)} TO {role}",
    ]


def retention_grants(role: str) -> list[str]:
    role = _role(role)
    return [f"GRANT USAGE ON SCHEMA {SCHEMA} TO {role}"] + [
        f"GRANT EXECUTE ON FUNCTION {SCHEMA}.{function} TO {role}" for function in PURGE_FUNCTIONS
    ]


def operator_grants(role: str) -> list[str]:
    role = _role(role)
    return (
        [f"GRANT USAGE ON SCHEMA {SCHEMA} TO {role}"]
        + [
            f"GRANT EXECUTE ON FUNCTION {SCHEMA}.{function} TO {role}"
            for function in ERASURE_FUNCTIONS
        ]
        + [f"GRANT SELECT ON {SCHEMA}.people_erasure_requests TO {role}"]
    )
