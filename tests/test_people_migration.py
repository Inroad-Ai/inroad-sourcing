"""The people migration (b06e02a4656b): sourcing-only, reversible, no change
to any existing table, no foreign key leaving the people tables, guards on
every table, and hardened definer functions (fixed search_path,
schema-qualified bodies, no dynamic SQL, no PUBLIC EXECUTE)."""

from __future__ import annotations

import asyncio
import re

import asyncpg
import pytest

from alembic import command
from app.db.people_privileges import DEFINER_FUNCTIONS, PEOPLE_TABLES
from app.db.people_suppression import PEOPLE_WRITE_LOCK
from app.domain.people import (
    AffiliationKind,
    ChannelKind,
    ChannelOrigin,
    ChannelSubject,
    ExtractionMethod,
    RoleFunction,
    RoleSeniority,
)
from app.domain.people_outcomes import PeopleFailureCode, PeopleRunErrorCode
from app.domain.people_suppression import SuppressionKind, SuppressionOrigin
from tests.test_signal_migration import _alembic, _model_diff, _query, _url

PEOPLE_REVISION = "b06e02a4656b"
OBSERVATIONS_REVISION = "796520d6c692"
PREVIOUS_REVISION = "0e7063f774f7"
SCRATCH_DB = "inroad_sourcing_people_migration_test"

_EXISTING_SHAPE = """
SELECT 'column', table_name, column_name || ':' || data_type || ':' || is_nullable || ':'
       || coalesce(column_default, '')
FROM information_schema.columns
WHERE table_schema = 'sourcing' AND NOT table_name = ANY(:people)
UNION ALL
SELECT 'constraint', t.relname, c.conname || ':' || pg_get_constraintdef(c.oid)
FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE n.nspname = 'sourcing' AND NOT t.relname = ANY(:people)
UNION ALL
SELECT 'index', tablename, indexdef FROM pg_indexes
WHERE schemaname = 'sourcing' AND NOT tablename = ANY(:people)
UNION ALL
SELECT 'trigger', event_object_table, trigger_name FROM information_schema.triggers
WHERE event_object_schema = 'sourcing' AND NOT event_object_table = ANY(:people)
UNION ALL
SELECT 'function', p.proname, md5(p.prosrc) FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname = 'sourcing' AND p.proname NOT LIKE 'people\\_%'
ORDER BY 1, 2, 3
"""

_FUNCTION_NAMES = (
    "people_row_guard",
    "people_truncate_guard",
    "people_check_identifiers",
    "people_erase",
    "people_erase_preview",
    "people_erase_register",
    "people_purge",
    "people_retention_overdue",
)


async def _recreate_scratch() -> None:
    admin = await asyncpg.connect(
        _url("postgres").replace("postgresql+asyncpg://", "postgresql://")
    )
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"')
        await admin.execute(f'CREATE DATABASE "{SCRATCH_DB}"')
    finally:
        await admin.close()


@pytest.fixture(scope="module")
def scratch_url():
    asyncio.run(_recreate_scratch())
    return _url(SCRATCH_DB)


def test_upgrade_downgrade_upgrade_leaves_everything_else_untouched(scratch_url):
    config = _alembic(scratch_url)
    people = list(PEOPLE_TABLES)
    command.upgrade(config, PREVIOUS_REVISION)
    before = asyncio.run(_query(scratch_url, _EXISTING_SHAPE, people=people))
    command.upgrade(config, PEOPLE_REVISION)
    after_upgrade = asyncio.run(_query(scratch_url, _EXISTING_SHAPE, people=people))
    command.downgrade(config, PREVIOUS_REVISION)
    after_downgrade = asyncio.run(_query(scratch_url, _EXISTING_SHAPE, people=people))
    assert before == after_upgrade == after_downgrade
    leftovers = asyncio.run(
        _query(
            scratch_url,
            "SELECT tablename FROM pg_tables WHERE tablename = ANY(:t) "
            "UNION ALL SELECT proname FROM pg_proc WHERE proname = ANY(:f)",
            t=people,
            f=list(_FUNCTION_NAMES),
        )
    )
    assert leftovers == []
    command.upgrade(config, "head")
    assert asyncio.run(_model_diff(scratch_url)) == []


async def test_people_tables_live_in_sourcing_only(test_database_url):
    found = await _query(
        test_database_url,
        "SELECT schemaname, tablename FROM pg_tables WHERE tablename = ANY(:t)",
        t=list(PEOPLE_TABLES),
    )
    assert sorted(found) == sorted(("sourcing", table) for table in PEOPLE_TABLES)
    assert len(PEOPLE_TABLES) == 14


async def test_people_foreign_keys_stay_within_people_tables(test_database_url):
    found = await _query(
        test_database_url,
        "SELECT src.relname, dst.relname, dn.nspname FROM pg_constraint c "
        "JOIN pg_class src ON src.oid = c.conrelid JOIN pg_class dst ON dst.oid = c.confrelid "
        "JOIN pg_namespace dn ON dn.oid = dst.relnamespace "
        "WHERE c.contype = 'f' AND (src.relname = ANY(:t) OR dst.relname = ANY(:t))",
        t=list(PEOPLE_TABLES),
    )
    assert found
    for source, target, schema in found:
        assert source in PEOPLE_TABLES and target in PEOPLE_TABLES and schema == "sourcing"


async def test_every_people_table_has_its_guards(test_database_url):
    triggers = await _query(
        test_database_url,
        # pg_trigger, not information_schema.triggers: the latter omits
        # TRUNCATE triggers.
        "SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'sourcing' AND c.relname = ANY(:t) AND NOT t.tgisinternal",
        t=list(PEOPLE_TABLES),
    )
    names = {(table, name) for table, name in triggers}
    for table in PEOPLE_TABLES:
        assert (table, f"{table}_truncate_guard") in names
    unguarded = {"people_runs", "people_collection_states"}
    for table in set(PEOPLE_TABLES) - unguarded:
        assert (table, f"{table}_row_guard") in names


async def test_definer_functions_are_hardened(test_database_url):
    rows = await _query(
        test_database_url,
        "SELECT p.proname, p.prosecdef, p.proconfig, p.prosrc, "
        "has_function_privilege('public', p.oid, 'EXECUTE') "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'sourcing' AND p.proname = ANY(:f)",
        f=list(_FUNCTION_NAMES),
    )
    by_name = {row[0]: row for row in rows}
    assert set(by_name) == set(_FUNCTION_NAMES)
    definers = {signature.split("(")[0] for signature in DEFINER_FUNCTIONS}
    for name, secdef, config, source, public_execute in rows:
        assert config == ["search_path=pg_catalog, pg_temp"], name
        assert not public_execute, name
        assert secdef is (name in definers), name
        # No dynamic SQL, no caller-chosen relation.
        assert not re.search(r"\bEXECUTE\s+(format|'|\w+\s*\|\|)", source, re.I), name
        assert "format(" not in source and "quote_ident" not in source, name


_RELATION = re.compile(
    r"\b(?:FROM|JOIN|UPDATE|INTO|DELETE\s+FROM)\s+([A-Za-z_][A-Za-z0-9_.]*)", re.IGNORECASE
)
_LOCAL_NAMES = {
    # CTEs, multi-argument unnest, and plpgsql row variables ("IS NOT
    # DISTINCT FROM old_row" reads like a FROM clause to this regex).
    "unnest",
    "gone",
    "added",
    "matched",
    "bounds",
    "required",
    "old_row",
    "new_row",
}


async def test_definer_bodies_qualify_every_relation(test_database_url):
    rows = await _query(
        test_database_url,
        "SELECT proname, prosrc FROM pg_proc WHERE proname = ANY(:f)",
        f=list(_FUNCTION_NAMES),
    )
    for name, source in rows:
        for relation in _RELATION.findall(source):
            lowered = relation.lower()
            if lowered.split(".")[0] in _LOCAL_NAMES or lowered.startswith(("v_", "n_")):
                continue
            assert lowered.startswith(("sourcing.", "pg_catalog.")), (name, relation)


async def test_lock_id_matches_the_application(test_database_url):
    rows = await _query(
        test_database_url,
        "SELECT proname, prosrc FROM pg_proc WHERE proname IN ('people_erase', 'people_purge')",
    )
    for name, source in rows:
        assert f"pg_advisory_xact_lock({PEOPLE_WRITE_LOCK})" in source, name


def _values(enum, *extra):
    return {member.value for member in enum} | set(extra)


_ENUM_CHECKS = [
    ("person_affiliations_kind_check", _values(AffiliationKind)),
    ("person_roles_function_check", _values(RoleFunction)),
    ("person_roles_seniority_check", _values(RoleSeniority)),
    ("contact_channels_kind_check", _values(ChannelKind)),
    ("contact_channels_subject_check", _values(ChannelSubject)),
    ("contact_channels_origin_check", _values(ChannelOrigin)),
    ("people_evidence_method_check", _values(ExtractionMethod)),
    ("people_suppressions_kind_check", _values(SuppressionKind)),
    ("people_suppressions_origin_check", _values(SuppressionOrigin)),
    ("people_runs_error_code_check", _values(PeopleRunErrorCode)),
    ("people_provider_attempts_failure_code_check", _values(PeopleFailureCode)),
]


@pytest.mark.parametrize(("constraint", "expected"), _ENUM_CHECKS)
async def test_enum_checks_match_the_python_enums(test_database_url, constraint, expected):
    found = await _query(
        test_database_url,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :c",
        c=constraint,
    )
    assert found, constraint
    listed = set(re.findall(r"'([a-z_]+)'::text", found[0][0]))
    assert listed == expected, (constraint, listed ^ expected)


async def test_stats_check_refuses_any_personal_value(test_database_url):
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(test_database_url)
    try:
        for stats in (
            '{"pages_read": 1, "note": "Jane Doe"}',
            '{"limits_hit": ["jane@acme.com"]}',
            '{"nested": {"a": 1}}',
            '{"limits_hit": "budget_exhausted"}',
        ):
            async with engine.connect() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO sourcing.people_collection_states (domain, provider) "
                        "VALUES ('stats.test', 'first_party') ON CONFLICT DO NOTHING"
                    )
                )
                with pytest.raises(DBAPIError) as refused:
                    await connection.execute(
                        text(
                            "INSERT INTO sourcing.people_provider_attempts (domain, provider, "
                            "lease_epoch, observed_at, outcome, stats) VALUES ('stats.test', "
                            "'first_party', 1, now(), 'succeeded', CAST(:s AS jsonb))"
                        ),
                        {"s": stats},
                    )
                assert refused.value.orig.sqlstate == "23514"
                await connection.rollback()
    finally:
        await engine.dispose()


_FUNCTION_SOURCES = (
    "SELECT p.proname, md5(p.prosrc), p.prosecdef, p.proconfig::text, "
    "has_function_privilege('public', p.oid, 'EXECUTE') FROM pg_proc p "
    "JOIN pg_namespace n ON n.oid = p.pronamespace "
    "WHERE n.nspname = 'sourcing' AND p.proname LIKE 'people\\_%' ORDER BY 1"
)


def test_observations_migration_round_trips_and_restores_function_bodies(scratch_url):
    """D20 (796520d6c692): the downgrade restores the previous definer
    bodies exactly; hardening (definer, search_path, no PUBLIC) survives."""
    config = _alembic(scratch_url)
    command.upgrade(config, "head")
    command.downgrade(config, PEOPLE_REVISION)  # start from the Stage 2 schema
    before = asyncio.run(_query(scratch_url, _FUNCTION_SOURCES))
    command.upgrade(config, OBSERVATIONS_REVISION)
    upgraded = asyncio.run(_query(scratch_url, _FUNCTION_SOURCES))
    old_digests = {row[0]: row[1] for row in before}
    changed = {row[0] for row in upgraded if old_digests.get(row[0]) != row[1]}
    assert changed == {"people_erase", "people_purge", "people_retention_overdue"}
    for _name, _digest, _secdef, config_text, public in upgraded:
        assert config_text == '{"search_path=pg_catalog, pg_temp"}'
        assert not public
    assert {row[0]: row[2] for row in upgraded} == {row[0]: row[2] for row in before}
    command.downgrade(config, PEOPLE_REVISION)
    assert asyncio.run(_query(scratch_url, _FUNCTION_SOURCES)) == before
    assert (
        asyncio.run(
            _query(
                scratch_url, "SELECT 1 FROM pg_tables WHERE tablename = 'people_page_observations'"
            )
        )
        == []
    )
    command.upgrade(config, "head")
    assert asyncio.run(_model_diff(scratch_url)) == []
