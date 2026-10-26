"""add the hn provider and signal identity tables

Revision ID: 370d96a80107
Revises: c4f1d2a9e7b3
Create Date: 2026-10-26 12:00:00.000000

Hacker News hiring posts (docs/signals/DESIGN.md section 19). Sourcing
schema only, and no data is rewritten.

- The provider, source-kind, claim-source and evidence-check CHECKs gain
  `hn_hiring`, `community_post`, `self_posted_third_party_site` and
  `excerpt_in_fetched_post`.
- signal_mentions (what one revision names) and
  signal_identity_resolutions (decisions about which domain a mention is)
  are new. Both are history: signal_history_guard() refuses every update
  and delete, and signal_truncate_guard() refuses TRUNCATE.
- signal_history_guard() with no arguments (no column may ever change)
  looped over a NULL TG_ARGV and failed with 22004 instead of its own
  55000. The update was still refused; the error now says why.

Downgrade restores the old CHECKs, which fails while any row uses a new
value - such rows must be removed deliberately first.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "370d96a80107"
down_revision: Union[str, Sequence[str], None] = "c4f1d2a9e7b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"

_PROVIDERS = ("first_party", "gdelt")
_SOURCE_KINDS = ("feed_item", "web_page", "news_index_record")
_CLAIM_SOURCES = ("company_statement", "third_party_report")
_EVIDENCE_CHECKS = ("excerpt_in_fetched_page", "excerpt_in_fetched_feed", "provider_metadata_only")

# (table, constraint, column, values before, values after)
_ENUM_CHECKS = (
    ("signal_source_items", "signal_source_items_provider_check", "provider", _PROVIDERS, ("hn_hiring",)),
    ("signal_collection_states", "signal_collection_states_provider_check", "provider", _PROVIDERS, ("hn_hiring",)),
    ("signal_sources", "signal_sources_provider_check", "provider", _PROVIDERS, ("hn_hiring",)),
    ("signal_source_items", "signal_source_items_kind_check", "kind", _SOURCE_KINDS, ("community_post",)),
    ("signal_source_revisions", "signal_source_revisions_kind_check", "kind", _SOURCE_KINDS, ("community_post",)),
    ("company_signals", "company_signals_claim_source_check", "claim_source", _CLAIM_SOURCES, ("self_posted_third_party_site",)),
    ("company_signals", "company_signals_evidence_check_check", "evidence_check", _EVIDENCE_CHECKS, ("excerpt_in_fetched_post",)),
)

_NEW_TABLES = ("signal_mentions", "signal_identity_resolutions")

# 0e7063f774f7's body, with TG_ARGV defaulted to an empty array. Errors
# carry the table/column name only, never row data.
_HISTORY_GUARD = """
CREATE OR REPLACE FUNCTION sourcing.signal_history_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    arg text;
    kind text;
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
    FOREACH arg IN ARRAY __ARGS__ LOOP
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
_ARGS_FIXED = "coalesce(TG_ARGV, '{}'::text[])"
_ARGS_BEFORE = "TG_ARGV"


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} in ({', '.join(repr(value) for value in values)})"


def _replace_check(table: str, name: str, condition: str) -> None:
    op.drop_constraint(name, table, schema=SCHEMA, type_="check")
    op.create_check_constraint(name, table, condition, schema=SCHEMA)


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(_HISTORY_GUARD.replace("__ARGS__", _ARGS_FIXED))
    for table, name, column, before, added in _ENUM_CHECKS:
        _replace_check(table, name, _in_list(column, before + added))

    op.create_table(
        "signal_mentions",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("source_item_id", sa.UUID(), nullable=False),
        sa.Column("revision_id", sa.UUID(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("mention_key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("links", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("kind in ('company')", name="signal_mentions_kind_check"),
        sa.CheckConstraint("mention_key ~ '^[0-9a-f]{32}$'", name="signal_mentions_key_check"),
        sa.CheckConstraint("char_length(name) BETWEEN 1 AND 200", name="signal_mentions_name_check"),
        sa.CheckConstraint(
            "jsonb_typeof(links) = 'array' AND jsonb_array_length(links) <= 10",
            name="signal_mentions_links_check",
        ),
        sa.ForeignKeyConstraint(
            ["revision_id", "source_item_id"],
            ["sourcing.signal_source_revisions.id", "sourcing.signal_source_revisions.source_item_id"],
            name="signal_mentions_revision_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("revision_id", "kind", "mention_key", name="signal_mentions_identity_key"),
        schema=SCHEMA,
    )
    op.create_index(
        "signal_mentions_source_item_idx",
        "signal_mentions",
        ["source_item_id", "mention_key"],
        unique=False,
        schema=SCHEMA,
    )

    op.create_table(
        "signal_identity_resolutions",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("mention_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("domain", sa.Text(), nullable=True),
        sa.Column("proof", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("resolver_version", sa.Text(), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "status in ('resolved', 'ambiguous', 'rejected')",
            name="signal_identity_resolutions_status_check",
        ),
        sa.CheckConstraint(
            "method in ('item_link_site_name')", name="signal_identity_resolutions_method_check"
        ),
        sa.CheckConstraint(
            "domain IS NULL OR char_length(domain) BETWEEN 1 AND 253",
            name="signal_identity_resolutions_domain_check",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(proof) = 'array' AND jsonb_array_length(proof) <= 6",
            name="signal_identity_resolutions_proof_check",
        ),
        sa.CheckConstraint(
            "status <> 'resolved' OR (domain IS NOT NULL AND jsonb_array_length(proof) > 0)",
            name="signal_identity_resolutions_resolved_check",
        ),
        sa.CheckConstraint(
            "char_length(resolver_version) BETWEEN 1 AND 20",
            name="signal_identity_resolutions_version_check",
        ),
        sa.ForeignKeyConstraint(
            ["mention_id"], ["sourcing.signal_mentions.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "mention_id", "decided_at", name="signal_identity_resolutions_mention_time_key"
        ),
        schema=SCHEMA,
    )

    for table in _NEW_TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_history_guard BEFORE UPDATE OR DELETE ON {SCHEMA}.{table} "
            f"FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.signal_history_guard()"
        )
        op.execute(
            f"CREATE TRIGGER {table}_truncate_guard BEFORE TRUNCATE ON {SCHEMA}.{table} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.signal_truncate_guard()"
        )


def downgrade() -> None:
    """Downgrade schema."""
    for table in reversed(_NEW_TABLES):
        op.drop_table(table, schema=SCHEMA)
    for table, name, column, before, _ in reversed(_ENUM_CHECKS):
        _replace_check(table, name, _in_list(column, before))
    op.execute(_HISTORY_GUARD.replace("__ARGS__", _ARGS_BEFORE))
