"""signal history hardening

Revision ID: 0e7063f774f7
Revises: 31019868ef26
Create Date: 2026-10-21 18:00:00.000000


(adversarial audit). Sourcing schema only; no change to any
non-signal table, and no data is rewritten.

- sourcing.signal_history_guard() runs with a fixed search_path, so a role
  that can create objects elsewhere cannot hijack the operators it uses.
  Its rules gain `widen_min` / `widen_max` (an observation window may only
  grow - first_observed_at earlier, last_observed_at later) and `set_once`
  (an excerpt's purge time cannot be rewritten). Revision windows use them
  instead of `free`, and the two `to_null` exceptions on attempt ids, which
  no legitimate path reaches (attempts are never deleted), are removed.
- company_signals and signal_source_items, the mutable heads, gain an
  UPDATE guard: the columns that say what a row is about (domain, type,
  role, claim key, source item, URL, provider...) are fixed, and their
  observation windows may only widen. Before this, only DELETE was refused.
- Every signal history and head table refuses TRUNCATE (row triggers do not
  fire on it).
- signal_runs gets two partial indexes for the recovery sweep's queries.

The guards stay what they were: protection against bugs and an application
role without owner privileges. A table owner or superuser can still disable
triggers - the role separation described in inroad-docs docs/architecture/services/sourcing.md is what makes
them binding.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0e7063f774f7'
down_revision: Union[str, Sequence[str], None] = '31019868ef26'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_SEARCH_PATH = "SET search_path = pg_catalog, pg_temp"

# Errors carry the table/column name only, never row data.
_HISTORY_GUARD_V2 = f"""
CREATE OR REPLACE FUNCTION sourcing.signal_history_guard() RETURNS trigger
LANGUAGE plpgsql {_SEARCH_PATH} AS $$
DECLARE
    arg text;
    kind text;
    col text;
    masked text[] := '{{}}';
    new_row jsonb;
    old_row jsonb;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'sourcing.% rows are history and cannot be deleted', TG_TABLE_NAME
            USING ERRCODE = '55000';
    END IF;
    new_row := to_jsonb(NEW);
    old_row := to_jsonb(OLD);
    FOREACH arg IN ARRAY TG_ARGV LOOP
        kind := split_part(arg, ':', 1);
        col := split_part(arg, ':', 2);
        masked := masked || col;
        CONTINUE WHEN new_row -> col IS NOT DISTINCT FROM old_row -> col;
        IF kind = 'to_null' THEN
            IF new_row -> col <> 'null'::jsonb THEN
                RAISE EXCEPTION 'sourcing.%.% may only be cleared', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSIF kind = 'set_once' THEN
            IF old_row -> col <> 'null'::jsonb THEN
                RAISE EXCEPTION 'sourcing.%.% may be set only once', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSIF kind = 'widen_min' THEN
            IF new_row ->> col IS NULL
               OR (new_row ->> col)::timestamptz > (old_row ->> col)::timestamptz THEN
                RAISE EXCEPTION 'sourcing.%.% may only move earlier', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSIF kind = 'widen_max' THEN
            IF new_row ->> col IS NULL
               OR (new_row ->> col)::timestamptz < (old_row ->> col)::timestamptz THEN
                RAISE EXCEPTION 'sourcing.%.% may only move later', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSIF kind <> 'free' THEN
            RAISE EXCEPTION 'unknown guard rule %', kind USING ERRCODE = '55000';
        END IF;
    END LOOP;
    IF (new_row - masked) IS DISTINCT FROM (old_row - masked) THEN
        RAISE EXCEPTION 'sourcing.% rows are immutable', TG_TABLE_NAME USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$
"""

# The Stage 2 body, restored on downgrade (5c9ffcd6464b's _HISTORY_GUARD).
_HISTORY_GUARD_V1 = """
CREATE OR REPLACE FUNCTION sourcing.signal_history_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    arg text;
    col text;
    masked text[] := '{}';
    new_row jsonb;
    old_row jsonb;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'sourcing.% rows are history and cannot be deleted', TG_TABLE_NAME
            USING ERRCODE = '55000';
    END IF;
    new_row := to_jsonb(NEW);
    old_row := to_jsonb(OLD);
    FOREACH arg IN ARRAY TG_ARGV LOOP
        col := split_part(arg, ':', 2);
        masked := masked || col;
        IF split_part(arg, ':', 1) = 'to_null'
           AND new_row -> col <> 'null'::jsonb
           AND new_row -> col IS DISTINCT FROM old_row -> col THEN
            RAISE EXCEPTION 'sourcing.%.% may only be cleared', TG_TABLE_NAME, col
                USING ERRCODE = '55000';
        END IF;
    END LOOP;
    IF (new_row - masked) IS DISTINCT FROM (old_row - masked) THEN
        RAISE EXCEPTION 'sourcing.% rows are immutable', TG_TABLE_NAME USING ERRCODE = '55000';
    END IF;
    RETURN NEW;
END;
$$
"""

# Heads are mutable, except what makes a row the row it is.
_HEAD_GUARD = f"""
CREATE FUNCTION sourcing.signal_head_guard() RETURNS trigger
LANGUAGE plpgsql {_SEARCH_PATH} AS $$
DECLARE
    arg text;
    kind text;
    col text;
    new_row jsonb := to_jsonb(NEW);
    old_row jsonb := to_jsonb(OLD);
BEGIN
    FOREACH arg IN ARRAY TG_ARGV LOOP
        kind := split_part(arg, ':', 1);
        col := split_part(arg, ':', 2);
        CONTINUE WHEN new_row -> col IS NOT DISTINCT FROM old_row -> col;
        IF kind = 'fixed' THEN
            RAISE EXCEPTION 'sourcing.%.% cannot change', TG_TABLE_NAME, col
                USING ERRCODE = '55000';
        ELSIF kind = 'widen_min' THEN
            IF new_row ->> col IS NULL
               OR (new_row ->> col)::timestamptz > (old_row ->> col)::timestamptz THEN
                RAISE EXCEPTION 'sourcing.%.% may only move earlier', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSIF kind = 'widen_max' THEN
            IF new_row ->> col IS NULL
               OR (new_row ->> col)::timestamptz < (old_row ->> col)::timestamptz THEN
                RAISE EXCEPTION 'sourcing.%.% may only move later', TG_TABLE_NAME, col
                    USING ERRCODE = '55000';
            END IF;
        ELSE
            RAISE EXCEPTION 'unknown guard rule %', kind USING ERRCODE = '55000';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$
"""

_TRUNCATE_GUARD = f"""
CREATE FUNCTION sourcing.signal_truncate_guard() RETURNS trigger
LANGUAGE plpgsql {_SEARCH_PATH} AS $$
BEGIN
    RAISE EXCEPTION 'sourcing.% is signal history and cannot be truncated', TG_TABLE_NAME
        USING ERRCODE = '55000';
END;
$$
"""

_WINDOW = ("widen_min:first_observed_at", "widen_max:last_observed_at")

# (table, Stage 2 guard arguments, Stage 6 guard arguments)
_HISTORY_ARGS = (
    (
        "signal_source_revisions",
        ("free:first_observed_at", "free:last_observed_at", "to_null:first_attempt_id"),
        _WINDOW,
    ),
    (
        "signal_evidence",
        ("to_null:excerpt", "free:excerpt_purged_at", "to_null:attempt_id"),
        ("to_null:excerpt", "set_once:excerpt_purged_at"),
    ),
)

_HEAD_ARGS = (
    (
        "company_signals",
        (
            "fixed:id",
            "fixed:domain",
            "fixed:signal_type",
            "fixed:claim_role",
            "fixed:claim_key",
            "fixed:source_item_id",
            "fixed:created_run_id",
            "fixed:created_at",
            *_WINDOW,
        ),
    ),
    (
        "signal_source_items",
        (
            "fixed:id",
            "fixed:provider",
            "fixed:source_key",
            "fixed:normalized_url",
            "fixed:kind",
            "fixed:publisher_host",
            "fixed:created_at",
            *_WINDOW,
        ),
    ),
)

_TRUNCATE_GUARDED = (
    "signal_provider_attempts",
    "signal_source_revisions",
    "signal_evidence",
    "signal_status_events",
    "signal_source_absences",
    "company_signals",
    "signal_source_items",
)


def _arguments(args: tuple[str, ...]) -> str:
    return ", ".join(f"'{arg}'" for arg in args)


def _history_trigger(table: str, args: tuple[str, ...]) -> None:
    op.execute(f"DROP TRIGGER {table}_history_guard ON sourcing.{table}")
    op.execute(
        f"CREATE TRIGGER {table}_history_guard BEFORE UPDATE OR DELETE ON sourcing.{table} "
        f"FOR EACH ROW EXECUTE FUNCTION sourcing.signal_history_guard({_arguments(args)})"
    )


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(_HISTORY_GUARD_V2)
    for table, _, args in _HISTORY_ARGS:
        _history_trigger(table, args)

    op.execute(_HEAD_GUARD)
    for table, args in _HEAD_ARGS:
        op.execute(
            f"CREATE TRIGGER {table}_head_guard BEFORE UPDATE ON sourcing.{table} "
            f"FOR EACH ROW EXECUTE FUNCTION sourcing.signal_head_guard({_arguments(args)})"
        )

    op.execute(_TRUNCATE_GUARD)
    for table in _TRUNCATE_GUARDED:
        op.execute(
            f"CREATE TRIGGER {table}_truncate_guard BEFORE TRUNCATE ON sourcing.{table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION sourcing.signal_truncate_guard()"
        )

    op.create_index(
        'signal_runs_running_claim_idx', 'signal_runs', ['claim_expires_at'], unique=False,
        schema='sourcing', postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        'signal_runs_pending_created_idx', 'signal_runs', ['created_at'], unique=False,
        schema='sourcing', postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        'signal_runs_pending_created_idx', table_name='signal_runs', schema='sourcing',
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.drop_index(
        'signal_runs_running_claim_idx', table_name='signal_runs', schema='sourcing',
        postgresql_where=sa.text("status = 'running'"),
    )
    for table in _TRUNCATE_GUARDED:
        op.execute(f"DROP TRIGGER {table}_truncate_guard ON sourcing.{table}")
    op.execute("DROP FUNCTION sourcing.signal_truncate_guard()")
    for table, _ in _HEAD_ARGS:
        op.execute(f"DROP TRIGGER {table}_head_guard ON sourcing.{table}")
    op.execute("DROP FUNCTION sourcing.signal_head_guard()")
    # The V1 body cannot parse V2 rules: restore the triggers' arguments first.
    op.execute(_HISTORY_GUARD_V1)
    for table, args, _ in _HISTORY_ARGS:
        _history_trigger(table, args)
    op.execute("ALTER FUNCTION sourcing.signal_history_guard() RESET search_path")
