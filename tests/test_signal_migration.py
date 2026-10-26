"""The company-signal migration (5c9ffcd6464b): sourcing-schema ownership,
reversibility, no change to any existing table, and model/migration
consistency. Runs against a scratch database of its own, so downgrading
never disturbs the shared test database."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import command
from app.core.settings import settings
from app.models import Base

SIGNAL_REVISION = "0e7063f774f7"  # head of the PR #7 migrations
PREVIOUS_REVISION = "463f4babba4f"
SCRATCH_DB = "inroad_sourcing_signal_migration_test"
_ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"

SIGNAL_TABLES = (
    "company_signals",
    "signal_collection_states",
    "signal_evidence",
    "signal_identity_resolutions",
    "signal_mentions",
    "signal_provider_attempts",
    "signal_runs",
    "signal_source_absences",
    "signal_source_items",
    "signal_source_revisions",
    "signal_sources",
    "signal_status_events",
)

# Everything about the tables that existed before this migration.
_EXISTING_SHAPE = """
SELECT 'column', table_name, column_name || ':' || data_type || ':' || is_nullable || ':'
       || coalesce(column_default, '')
FROM information_schema.columns
WHERE table_schema = 'sourcing' AND NOT table_name = ANY(:signal)
UNION ALL
SELECT 'constraint', t.relname, c.conname || ':' || pg_get_constraintdef(c.oid)
FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE n.nspname = 'sourcing' AND NOT t.relname = ANY(:signal)
UNION ALL
SELECT 'index', tablename, indexdef FROM pg_indexes
WHERE schemaname = 'sourcing' AND NOT tablename = ANY(:signal)
UNION ALL
SELECT 'trigger', event_object_table, trigger_name FROM information_schema.triggers
WHERE event_object_schema = 'sourcing' AND NOT event_object_table = ANY(:signal)
ORDER BY 1, 2, 3
"""


def _url(dbname: str) -> str:
    base, _, _ = settings.database_url.rpartition("/")
    return f"{base}/{dbname}"


async def _recreate_scratch() -> None:
    admin = _url("postgres").replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(admin)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"')
        await conn.execute(f'CREATE DATABASE "{SCRATCH_DB}"')
    finally:
        await conn.close()


def _alembic(url: str) -> Config:
    config = Config(str(_ALEMBIC_INI))
    config.attributes["configure_url"] = url
    return config


async def _query(url: str, sql: str, **params: Any) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            return list((await connection.execute(text(sql), params)).all())
    finally:
        await engine.dispose()


def _include_sourcing_only(name: str | None, type_: str, parent_names: dict) -> bool:
    # Same filter as alembic/env.py: never diff another service's schema.
    return name == "sourcing" if type_ == "schema" else True


async def _model_diff(url: str) -> list[Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:

            def diff(sync_connection: Any) -> list[Any]:
                context = MigrationContext.configure(
                    sync_connection,
                    opts={
                        "include_schemas": True,
                        "include_name": _include_sourcing_only,
                        "version_table_schema": "sourcing",
                    },
                )
                return list(compare_metadata(context, Base.metadata))

            return await connection.run_sync(diff)
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def scratch_url():
    asyncio.run(_recreate_scratch())
    return _url(SCRATCH_DB)


def test_upgrade_downgrade_upgrade_leaves_existing_tables_untouched(scratch_url):
    config = _alembic(scratch_url)
    signal = list(SIGNAL_TABLES)

    command.upgrade(config, PREVIOUS_REVISION)
    before = asyncio.run(_query(scratch_url, _EXISTING_SHAPE, signal=signal))
    command.upgrade(config, SIGNAL_REVISION)
    after_upgrade = asyncio.run(_query(scratch_url, _EXISTING_SHAPE, signal=signal))
    command.downgrade(config, PREVIOUS_REVISION)
    after_downgrade = asyncio.run(_query(scratch_url, _EXISTING_SHAPE, signal=signal))

    assert before == after_upgrade == after_downgrade
    leftovers = asyncio.run(
        _query(
            scratch_url,
            "SELECT tablename FROM pg_tables WHERE tablename = ANY(:t) "
            "UNION ALL SELECT proname FROM pg_proc WHERE proname IN "
            "('signal_history_guard', 'signal_head_guard', 'signal_truncate_guard')",
            t=signal,
        )
    )
    assert leftovers == []

    command.upgrade(config, "head")
    assert asyncio.run(_model_diff(scratch_url)) == []


def test_models_and_migrations_agree(test_database_url):
    assert asyncio.run(_model_diff(test_database_url)) == []


async def test_signal_tables_live_in_sourcing_only(test_database_url):
    found = await _query(
        test_database_url,
        "SELECT schemaname, tablename FROM pg_tables WHERE tablename = ANY(:t)",
        t=list(SIGNAL_TABLES),
    )
    assert {schema for schema, _ in found} == {"sourcing"}
    assert sorted(table for _, table in found) == sorted(SIGNAL_TABLES)


async def test_signal_foreign_keys_stay_within_the_signal_tables(test_database_url):
    """No cross-service FK, and no FK into the existing research tables."""
    found = await _query(
        test_database_url,
        "SELECT t.relname, rn.nspname, r.relname FROM pg_constraint c "
        "JOIN pg_class t ON c.conrelid = t.oid JOIN pg_namespace n ON t.relnamespace = n.oid "
        "JOIN pg_class r ON c.confrelid = r.oid JOIN pg_namespace rn ON r.relnamespace = rn.oid "
        "WHERE c.contype = 'f' AND n.nspname = 'sourcing' AND t.relname = ANY(:t)",
        t=list(SIGNAL_TABLES),
    )
    assert found
    assert {schema for _, schema, _ in found} == {"sourcing"}
    assert {target for _, _, target in found} <= set(SIGNAL_TABLES)


async def test_existing_tables_reference_nothing_new(test_database_url):
    found = await _query(
        test_database_url,
        "SELECT t.relname FROM pg_constraint c JOIN pg_class t ON c.conrelid = t.oid "
        "JOIN pg_class r ON c.confrelid = r.oid "
        "WHERE c.contype = 'f' AND r.relname = ANY(:t) AND NOT t.relname = ANY(:t)",
        t=list(SIGNAL_TABLES),
    )
    assert found == []


@pytest.mark.parametrize(
    ("table", "delete_rule"),
    [
        ("signal_evidence", "r"),  # RESTRICT: history is not cascaded away
        ("signal_status_events", "r"),
        ("signal_source_revisions", "r"),
        ("signal_source_absences", "r"),
        ("signal_mentions", "r"),
        ("signal_identity_resolutions", "r"),
    ],
)
async def test_history_foreign_keys_restrict_deletes(test_database_url, table, delete_rule):
    rules = await _query(
        test_database_url,
        "SELECT DISTINCT confdeltype::text FROM pg_constraint "
        "WHERE conrelid = ('sourcing.' || :t)::regclass AND contype = 'f' "
        "AND confrelid <> 'sourcing.signal_provider_attempts'::regclass "
        "AND confrelid <> 'sourcing.signal_runs'::regclass",
        t=table,
    )
    assert rules == [(delete_rule,)]


async def test_history_guards_are_installed(test_database_url):
    triggers = await _query(
        test_database_url,
        "SELECT DISTINCT event_object_table FROM information_schema.triggers "
        "WHERE event_object_schema = 'sourcing' AND trigger_name LIKE '%history_guard'",
    )
    assert {table for (table,) in triggers} == {
        "company_signals",
        "signal_evidence",
        "signal_identity_resolutions",
        "signal_mentions",
        "signal_provider_attempts",
        "signal_source_absences",
        "signal_source_items",
        "signal_source_revisions",
        "signal_status_events",
    }


@pytest.mark.parametrize(
    ("constraint", "columns"),
    [
        ("company_signals_identity_key", ["domain", "signal_type", "source_item_id", "claim_key"]),
        ("signal_source_items_provider_source_key_key", ["provider", "source_key"]),
        ("signal_source_revisions_item_hash_key", ["source_item_id", "revision_hash"]),
        ("signal_evidence_identity_key", ["signal_id", "revision_id", "excerpt_sha256"]),
        (
            "signal_provider_attempts_run_provider_epoch_key",
            ["signal_run_id", "provider", "lease_epoch"],
        ),
        ("signal_mentions_identity_key", ["revision_id", "kind", "mention_key"]),
        ("signal_identity_resolutions_mention_time_key", ["mention_id", "decided_at"]),
    ],
)
async def test_identity_constraints(test_database_url, constraint, columns):
    found = await _query(
        test_database_url,
        "SELECT a.attname FROM pg_constraint c "
        "CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, position) "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum "
        "WHERE c.conname = :c ORDER BY k.position",
        c=constraint,
    )
    assert [name for (name,) in found] == columns


def _enum_checks():
    """Every CHECK that lists enum values, paired with the Python enum it
    must match. Alembic's autogenerate does not compare CHECK constraints,
    so without this a value added in Python but not in a migration would
    only fail at insert time."""
    from app.domain.signal_batch import SourceFoundVia, SourceRegistryKind
    from app.domain.signal_identity import MentionKind, ResolutionMethod, ResolutionStatus
    from app.domain.signal_lifecycle import (
        InvalidationReason,
        LifecycleEventKind,
        SignalLifecycleStatus,
    )
    from app.domain.signal_outcomes import CollectionStatus, RunErrorCode
    from app.domain.signals import (
        ClaimSource,
        DatePrecision,
        EventDateBasis,
        EvidenceCheck,
        EvidenceKind,
        PublishedAtSource,
        PublisherRelation,
        SignalFailureCode,
        SignalProvider,
        SignalType,
        SourceKind,
    )

    def values(enum, *extra):
        return {member.value for member in enum} | set(extra)

    return [
        ("signal_runs_collection_status_check", values(CollectionStatus)),
        ("signal_runs_error_code_check", values(RunErrorCode)),
        ("signal_collection_states_provider_check", values(SignalProvider)),
        ("signal_source_items_provider_check", values(SignalProvider)),
        ("signal_sources_provider_check", values(SignalProvider)),
        ("signal_source_revisions_kind_check", values(SourceKind)),
        ("signal_mentions_kind_check", values(MentionKind)),
        ("signal_identity_resolutions_status_check", values(ResolutionStatus)),
        ("signal_identity_resolutions_method_check", values(ResolutionMethod)),
        ("signal_collection_states_failure_code_check", values(SignalFailureCode)),
        ("signal_provider_attempts_failure_code_check", values(SignalFailureCode)),
        ("signal_source_items_kind_check", values(SourceKind)),
        ("signal_source_revisions_published_source_check", values(PublishedAtSource)),
        ("company_signals_type_check", values(SignalType)),
        ("company_signals_claim_source_check", values(ClaimSource)),
        ("company_signals_evidence_check_check", values(EvidenceCheck)),
        ("company_signals_publisher_relation_check", values(PublisherRelation)),
        ("company_signals_event_date_precision_check", values(DatePrecision)),
        ("company_signals_event_date_basis_check", values(EventDateBasis)),
        ("company_signals_lifecycle_status_check", values(SignalLifecycleStatus)),
        ("company_signals_invalidation_reason_check", values(InvalidationReason)),
        ("signal_evidence_kind_check", values(EvidenceKind)),
        ("signal_status_events_kind_check", values(LifecycleEventKind)),
        ("signal_sources_kind_check", values(SourceRegistryKind)),
        ("signal_sources_found_via_check", values(SourceFoundVia)),
        ("signal_sources_fetch_outcome_check", values(SignalFailureCode, "ok")),
    ]


@pytest.mark.parametrize(("constraint", "expected"), _enum_checks())
async def test_enum_checks_in_the_database_match_the_python_enums(
    test_database_url, constraint, expected
):
    import re

    found = await _query(
        test_database_url,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :c",
        c=constraint,
    )
    assert found, constraint
    listed = set(re.findall(r"'([a-z_]+)'::text", found[0][0]))
    assert listed == expected, (constraint, listed ^ expected)
