"""add company signal tables

Revision ID: 5c9ffcd6464b
Revises: 463f4babba4f
Create Date: 2026-10-20 20:50:18.701183

PR #7 Stage 2: company-signal persistence. Purely additive and entirely in
the sourcing schema: nine new tables, one function, history triggers. No
existing table is altered, and every foreign key points at one of the new
tables (none at research_runs or any other schema). See
docs/signals/DESIGN.md section 11.

- signal_runs: one collection request (request_id idempotency) with
  run-claim fencing (`attempt`, `claim_expires_at`).
- signal_collection_states: per (domain, provider) lease + fencing token
  (`lease_epoch`) + last attempt; the row every batch locks first.
- signal_provider_attempts: append-only audit of each applied attempt and
  the batch idempotency key (run, provider, lease_epoch).
- signal_source_items: a source item, (provider, source_key), with an
  order-safe head (first/last seen present, newest revision, removal).
- signal_source_revisions: immutable content per (item, revision hash).
- company_signals: one claim per (domain, type, item, claim_key).
- signal_evidence: immutable excerpts per (signal, revision, excerpt hash);
  composite FKs pin both the signal and the revision to one source item.
- signal_status_events: append-only lifecycle audit.
- signal_source_absences: append-only 404/410 observations per attempt.

History is protected twice: RESTRICT foreign keys (an item, revision or
signal that anything refers to cannot be deleted), and
sourcing.signal_history_guard() triggers that refuse deletes and any update
other than the listed exceptions (observation windows moving, FK SET NULL,
evidence-text purge). There is deliberately no session-variable bypass:
any role can set a custom variable, so it would be no boundary at all. The
only ways around the guard are privileged - `SET session_replication_role =
replica` (superuser, or an explicit `GRANT SET ON PARAMETER`), under which
ordinary triggers do not fire, or the table owner disabling the trigger
(DDL). Retention tooling and test cleanup use the former. This is a real
boundary only when the application connects as a role that is neither
superuser nor table owner - see docs/signals/DESIGN.md section 11.

Indexes follow the queries in app/db/signal_*.py only: every unique key
doubles as the lookup index for its leading columns, plus
company_signals (source_item_id, domain) for claim-absence and removal
processing. No speculative read-path indexes (the read endpoint is Stage 5).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '5c9ffcd6464b'
down_revision: Union[str, Sequence[str], None] = '463f4babba4f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Columns named "to_null:<col>" may only be cleared (an FK's ON DELETE SET
# NULL, or an excerpt purge); "free:<col>" may change (observation windows);
# every other column is immutable. Deletes are refused. Errors carry the
# table/column name only, never row data.
_HISTORY_GUARD = """
CREATE FUNCTION sourcing.signal_history_guard() RETURNS trigger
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

# (table, events, guard arguments)
_GUARDED = (
    ("signal_provider_attempts", "UPDATE OR DELETE", ("to_null:signal_run_id",)),
    (
        "signal_source_revisions",
        "UPDATE OR DELETE",
        ("free:first_observed_at", "free:last_observed_at", "to_null:first_attempt_id"),
    ),
    (
        "signal_evidence",
        "UPDATE OR DELETE",
        ("to_null:excerpt", "free:excerpt_purged_at", "to_null:attempt_id"),
    ),
    ("signal_status_events", "UPDATE OR DELETE", ("to_null:signal_run_id",)),
    ("signal_source_absences", "UPDATE OR DELETE", ()),
    # Mutable heads, but never deleted.
    ("company_signals", "DELETE", ()),
    ("signal_source_items", "DELETE", ()),
)


def _create_history_guards() -> None:
    op.execute(_HISTORY_GUARD)
    for table, events, args in _GUARDED:
        arguments = ", ".join(f"'{arg}'" for arg in args)
        op.execute(
            f"CREATE TRIGGER {table}_history_guard BEFORE {events} ON sourcing.{table} "
            f"FOR EACH ROW EXECUTE FUNCTION sourcing.signal_history_guard({arguments})"
        )


def upgrade() -> None:
    """Upgrade schema."""
    # ### commands auto generated by Alembic - please adjust! ###
    op.create_table('signal_runs',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('request_id', sa.Text(), nullable=False),
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), server_default=sa.text("'pending'"), nullable=False),
    sa.Column('attempt', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('claim_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('collection_status', sa.Text(), nullable=True),
    sa.Column('error_code', sa.Text(), nullable=True),
    sa.Column('error_message', sa.Text(), nullable=True),
    sa.Column('summary', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("(status = 'failed') = (error_code IS NOT NULL)", name='signal_runs_failed_check'),
    sa.CheckConstraint("collection_status IS NULL OR collection_status in ('ok', 'partial', 'failed')", name='signal_runs_collection_status_check'),
    sa.CheckConstraint("error_code IS NULL OR error_code in ('no_providers_enabled', 'collection_failed', 'persistence_failed', 'collection_in_progress', 'collection_disabled', 'dispatch_failed', 'unexpected_error')", name='signal_runs_error_code_check'),
    sa.CheckConstraint("status <> 'completed' OR collection_status IN ('ok', 'partial')", name='signal_runs_completed_check'),
    sa.CheckConstraint("status <> 'running' OR claim_expires_at IS NOT NULL", name='signal_runs_running_claim_check'),
    sa.CheckConstraint("status in ('pending', 'running', 'completed', 'failed')", name='signal_runs_status_check'),
    sa.CheckConstraint('(error_code IS NULL) = (error_message IS NULL)', name='signal_runs_error_pair_check'),
    sa.CheckConstraint('attempt >= 0', name='signal_runs_attempt_check'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('request_id', name='signal_runs_request_id_key'),
    schema='sourcing'
    )
    op.create_table('signal_source_items',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('provider', sa.Text(), nullable=False),
    sa.Column('source_key', sa.Text(), nullable=False),
    sa.Column('normalized_url', sa.Text(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('publisher_host', sa.Text(), nullable=False),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('current_revision_hash', sa.Text(), nullable=False),
    sa.Column('removed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("current_revision_hash ~ '^[0-9a-f]{64}$'", name='signal_source_items_revision_check'),
    sa.CheckConstraint("kind in ('feed_item', 'web_page', 'news_index_record')", name='signal_source_items_kind_check'),
    sa.CheckConstraint("provider in ('first_party', 'gdelt')", name='signal_source_items_provider_check'),
    sa.CheckConstraint("source_key ~ '^[0-9a-f]{64}$'", name='signal_source_items_key_check'),
    sa.CheckConstraint('char_length(normalized_url) <= 2048', name='signal_source_items_url_length_check'),
    sa.CheckConstraint('first_observed_at <= last_observed_at', name='signal_source_items_observed_check'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('provider', 'source_key', name='signal_source_items_provider_source_key_key'),
    schema='sourcing'
    )
    op.create_table('signal_collection_states',
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('provider', sa.Text(), nullable=False),
    sa.Column('lease_run_id', sa.UUID(), nullable=True),
    sa.Column('lease_epoch', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_attempt_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_attempt_run_id', sa.UUID(), nullable=True),
    sa.Column('last_attempt_outcome', sa.Text(), nullable=True),
    sa.Column('last_failure_code', sa.Text(), nullable=True),
    sa.Column('last_usable_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_complete_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('consecutive_failures', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("last_attempt_outcome IS NULL OR last_attempt_outcome in ('no_sources', 'succeeded', 'partial', 'failed')", name='signal_collection_states_outcome_check'),
    sa.CheckConstraint("last_failure_code IS NULL OR last_failure_code in ('unsafe_url', 'redirect_rejected', 'response_too_large', 'unsupported_content', 'timeout', 'network_error', 'not_found', 'rate_limited', 'provider_unavailable', 'unexpected_status', 'rate_gate_unavailable', 'robots_disallowed', 'robots_unavailable', 'malformed_content', 'budget_exhausted', 'deadline_exceeded', 'item_limit_reached', 'persist_failed', 'ambiguous_identity', 'unexpected_error')", name='signal_collection_states_failure_code_check'),
    sa.CheckConstraint("provider in ('first_party', 'gdelt')", name='signal_collection_states_provider_check'),
    sa.CheckConstraint('consecutive_failures >= 0', name='signal_collection_states_failures_check'),
    sa.CheckConstraint('lease_epoch >= 0', name='signal_collection_states_epoch_check'),
    sa.ForeignKeyConstraint(['last_attempt_run_id'], ['sourcing.signal_runs.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['lease_run_id'], ['sourcing.signal_runs.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('domain', 'provider'),
    schema='sourcing'
    )
    op.create_table('signal_provider_attempts',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('signal_run_id', sa.UUID(), nullable=True),
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('provider', sa.Text(), nullable=False),
    sa.Column('lease_epoch', sa.BigInteger(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('outcome', sa.Text(), nullable=False),
    sa.Column('failure_code', sa.Text(), nullable=True),
    sa.Column('classifier_version', sa.Text(), nullable=False),
    sa.Column('stats', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('recorded_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("(outcome in ('failed', 'partial')) = (failure_code IS NOT NULL)", name='signal_provider_attempts_failure_pair_check'),
    sa.CheckConstraint("failure_code IS NULL OR failure_code in ('unsafe_url', 'redirect_rejected', 'response_too_large', 'unsupported_content', 'timeout', 'network_error', 'not_found', 'rate_limited', 'provider_unavailable', 'unexpected_status', 'rate_gate_unavailable', 'robots_disallowed', 'robots_unavailable', 'malformed_content', 'budget_exhausted', 'deadline_exceeded', 'item_limit_reached', 'persist_failed', 'ambiguous_identity', 'unexpected_error')", name='signal_provider_attempts_failure_code_check'),
    sa.CheckConstraint("outcome in ('no_sources', 'succeeded', 'partial', 'failed')", name='signal_provider_attempts_outcome_check'),
    sa.ForeignKeyConstraint(['domain', 'provider'], ['sourcing.signal_collection_states.domain', 'sourcing.signal_collection_states.provider'], name='signal_provider_attempts_state_fkey', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['signal_run_id'], ['sourcing.signal_runs.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('signal_run_id', 'provider', 'lease_epoch', name='signal_provider_attempts_run_provider_epoch_key'),
    schema='sourcing'
    )
    op.create_table('signal_source_absences',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('source_item_id', sa.UUID(), nullable=False),
    sa.Column('attempt_id', sa.UUID(), nullable=False),
    sa.Column('http_status', sa.Integer(), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('http_status IN (404, 410)', name='signal_source_absences_status_check'),
    sa.ForeignKeyConstraint(['attempt_id'], ['sourcing.signal_provider_attempts.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['source_item_id'], ['sourcing.signal_source_items.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('source_item_id', 'attempt_id', name='signal_source_absences_item_attempt_key'),
    schema='sourcing'
    )
    op.create_table('signal_source_revisions',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('source_item_id', sa.UUID(), nullable=False),
    sa.Column('revision_hash', sa.Text(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('observed_url', sa.Text(), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('published_at_source', sa.Text(), nullable=True),
    sa.Column('provider_seen_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('first_attempt_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("kind in ('feed_item', 'web_page', 'news_index_record')", name='signal_source_revisions_kind_check'),
    sa.CheckConstraint("published_at_source IS NULL OR published_at_source in ('json_ld_date_published', 'meta_article_published_time', 'feed_published', 'time_element')", name='signal_source_revisions_published_source_check'),
    sa.CheckConstraint("revision_hash ~ '^[0-9a-f]{64}$'", name='signal_source_revisions_hash_check'),
    sa.CheckConstraint('(published_at IS NULL) = (published_at_source IS NULL)', name='signal_source_revisions_published_pair_check'),
    sa.CheckConstraint('char_length(observed_url) <= 2048', name='signal_source_revisions_url_length_check'),
    sa.CheckConstraint('char_length(title) BETWEEN 1 AND 300', name='signal_source_revisions_title_check'),
    sa.CheckConstraint('first_observed_at <= last_observed_at', name='signal_source_revisions_observed_check'),
    sa.ForeignKeyConstraint(['first_attempt_id'], ['sourcing.signal_provider_attempts.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['source_item_id'], ['sourcing.signal_source_items.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('id', 'source_item_id', name='signal_source_revisions_id_item_key'),
    sa.UniqueConstraint('source_item_id', 'revision_hash', name='signal_source_revisions_item_hash_key'),
    schema='sourcing'
    )
    op.create_table('company_signals',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('signal_type', sa.Text(), nullable=False),
    sa.Column('claim_role', sa.Text(), nullable=True),
    sa.Column('claim_key', sa.Text(), nullable=False),
    sa.Column('claim_subject', sa.Text(), server_default=sa.text("''"), nullable=False),
    sa.Column('source_item_id', sa.UUID(), nullable=False),
    sa.Column('current_revision_id', sa.UUID(), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('counterparty', sa.Text(), nullable=True),
    sa.Column('publisher_relation', sa.Text(), nullable=False),
    sa.Column('participant_basis', sa.Text(), nullable=False),
    sa.Column('matched_alias', sa.Text(), nullable=True),
    sa.Column('company_site', sa.Text(), nullable=True),
    sa.Column('claim_source', sa.Text(), nullable=False),
    sa.Column('evidence_check', sa.Text(), nullable=False),
    sa.Column('independent_verification', sa.Text(), server_default=sa.text("'unverified'"), nullable=False),
    sa.Column('event_date', sa.Date(), nullable=True),
    sa.Column('event_date_precision', sa.Text(), nullable=True),
    sa.Column('event_date_basis', sa.Text(), nullable=True),
    sa.Column('event_date_evidence', sa.Text(), nullable=True),
    sa.Column('classifier_version', sa.Text(), nullable=False),
    sa.Column('lifecycle_status', sa.Text(), server_default=sa.text("'active'"), nullable=False),
    sa.Column('invalidation_reason', sa.Text(), nullable=True),
    sa.Column('lifecycle_changed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('first_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('created_run_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("(lifecycle_status = 'invalidated') = (invalidation_reason IS NOT NULL)", name='company_signals_lifecycle_pair_check'),
    sa.CheckConstraint("(publisher_relation = 'first_party') = (claim_source = 'company_statement')", name='company_signals_claim_source_relation_check'),
    sa.CheckConstraint("(signal_type = 'acquisition' AND claim_role in ('acquired', 'acquirer')) OR (signal_type = 'leadership_change' AND claim_role in ('departed', 'joined')) OR (NOT signal_type in ('acquisition', 'leadership_change') AND claim_role IS NULL)", name='company_signals_role_check'),
    sa.CheckConstraint("claim_key ~ '^[0-9a-f]{32}$'", name='company_signals_claim_key_check'),
    sa.CheckConstraint("claim_source in ('company_statement', 'third_party_report')", name='company_signals_claim_source_check'),
    sa.CheckConstraint("event_date_basis IS NULL OR event_date_basis in ('explicit_in_text', 'relative_to_publication')", name='company_signals_event_date_basis_check'),
    sa.CheckConstraint("event_date_precision IS NULL OR event_date_precision in ('day', 'month', 'year')", name='company_signals_event_date_precision_check'),
    sa.CheckConstraint("evidence_check in ('excerpt_in_fetched_page', 'excerpt_in_fetched_feed', 'provider_metadata_only')", name='company_signals_evidence_check_check'),
    sa.CheckConstraint("independent_verification in ('unverified')", name='company_signals_verification_check'),
    sa.CheckConstraint("invalidation_reason IS NULL OR invalidation_reason in ('claim_absent_from_revision', 'source_removed', 'manual_review')", name='company_signals_invalidation_reason_check'),
    sa.CheckConstraint("lifecycle_status in ('active', 'invalidated')", name='company_signals_lifecycle_status_check'),
    sa.CheckConstraint("participant_basis <> 'first_person_statement' OR publisher_relation = 'first_party'", name='company_signals_first_person_check'),
    sa.CheckConstraint("participant_basis <> 'named_subject' OR matched_alias IS NOT NULL", name='company_signals_named_subject_check'),
    sa.CheckConstraint("participant_basis in ('first_person_statement', 'named_subject')", name='company_signals_participant_basis_check'),
    sa.CheckConstraint("publisher_relation <> 'first_party' OR company_site IS NOT NULL", name='company_signals_first_party_site_check'),
    sa.CheckConstraint("publisher_relation in ('first_party', 'third_party')", name='company_signals_publisher_relation_check'),
    sa.CheckConstraint("signal_type in ('funding', 'acquisition', 'leadership_change', 'hiring_announcement', 'expansion', 'partnership', 'product_launch', 'layoff')", name='company_signals_type_check'),
    sa.CheckConstraint('(event_date IS NULL) = (event_date_precision IS NULL) AND (event_date IS NULL) = (event_date_basis IS NULL) AND (event_date IS NULL) = (event_date_evidence IS NULL)', name='company_signals_event_date_check'),
    sa.CheckConstraint('char_length(claim_subject) <= 200', name='company_signals_claim_subject_check'),
    sa.CheckConstraint('char_length(title) BETWEEN 1 AND 300', name='company_signals_title_check'),
    sa.CheckConstraint('counterparty IS NULL OR char_length(counterparty) <= 200', name='company_signals_counterparty_check'),
    sa.CheckConstraint('description IS NULL OR char_length(description) <= 1000', name='company_signals_description_check'),
    sa.CheckConstraint('first_observed_at <= last_observed_at', name='company_signals_observed_check'),
    sa.ForeignKeyConstraint(['created_run_id'], ['sourcing.signal_runs.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['current_revision_id', 'source_item_id'], ['sourcing.signal_source_revisions.id', 'sourcing.signal_source_revisions.source_item_id'], name='company_signals_current_revision_fkey', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['source_item_id'], ['sourcing.signal_source_items.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('domain', 'signal_type', 'source_item_id', 'claim_key', name='company_signals_identity_key'),
    sa.UniqueConstraint('id', 'source_item_id', name='company_signals_id_item_key'),
    schema='sourcing'
    )
    op.create_index('company_signals_source_item_id_domain_idx', 'company_signals', ['source_item_id', 'domain'], unique=False, schema='sourcing')
    op.create_table('signal_evidence',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('signal_id', sa.UUID(), nullable=False),
    sa.Column('source_item_id', sa.UUID(), nullable=False),
    sa.Column('revision_id', sa.UUID(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('excerpt', sa.Text(), nullable=True),
    sa.Column('excerpt_sha256', sa.Text(), nullable=False),
    sa.Column('matched_rule', sa.Text(), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('attempt_id', sa.UUID(), nullable=True),
    sa.Column('excerpt_purged_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("excerpt_sha256 ~ '^[0-9a-f]{64}$'", name='signal_evidence_sha_check'),
    sa.CheckConstraint("kind in ('title', 'summary', 'body_text', 'provider_title')", name='signal_evidence_kind_check'),
    sa.CheckConstraint('(excerpt IS NULL) = (excerpt_purged_at IS NOT NULL)', name='signal_evidence_purge_check'),
    sa.CheckConstraint('char_length(matched_rule) BETWEEN 1 AND 100', name='signal_evidence_matched_rule_check'),
    sa.CheckConstraint('excerpt IS NULL OR char_length(excerpt) BETWEEN 1 AND 300', name='signal_evidence_excerpt_length_check'),
    sa.ForeignKeyConstraint(['attempt_id'], ['sourcing.signal_provider_attempts.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['revision_id', 'source_item_id'], ['sourcing.signal_source_revisions.id', 'sourcing.signal_source_revisions.source_item_id'], name='signal_evidence_revision_fkey', ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['signal_id', 'source_item_id'], ['sourcing.company_signals.id', 'sourcing.company_signals.source_item_id'], name='signal_evidence_signal_fkey', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('signal_id', 'revision_id', 'excerpt_sha256', name='signal_evidence_identity_key'),
    schema='sourcing'
    )
    op.create_table('signal_status_events',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('signal_id', sa.UUID(), nullable=False),
    sa.Column('event_kind', sa.Text(), nullable=False),
    sa.Column('from_status', sa.Text(), nullable=True),
    sa.Column('to_status', sa.Text(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('actor', sa.Text(), nullable=False),
    sa.Column('signal_run_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("(to_status = 'invalidated') = (reason IS NOT NULL)", name='signal_status_events_reason_pair_check'),
    sa.CheckConstraint("actor in ('system', 'manual')", name='signal_status_events_actor_check'),
    sa.CheckConstraint("event_kind in ('claim_observed', 'claim_absent_from_revision', 'source_removal_confirmed', 'manual_invalidation', 'manual_reactivation')", name='signal_status_events_kind_check'),
    sa.CheckConstraint("from_status IS NULL OR from_status in ('active', 'invalidated')", name='signal_status_events_from_check'),
    sa.CheckConstraint("reason IS NULL OR reason in ('claim_absent_from_revision', 'source_removed', 'manual_review')", name='signal_status_events_reason_check'),
    sa.CheckConstraint("to_status in ('active', 'invalidated')", name='signal_status_events_to_check'),
    sa.CheckConstraint('from_status IS DISTINCT FROM to_status OR reason IS NOT NULL', name='signal_status_events_change_check'),
    sa.ForeignKeyConstraint(['signal_id'], ['sourcing.company_signals.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['signal_run_id'], ['sourcing.signal_runs.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('signal_id', 'observed_at', name='signal_status_events_signal_time_key'),
    schema='sourcing'
    )
    # ### end Alembic commands ###
    _create_history_guards()


def downgrade() -> None:
    """Downgrade schema."""
    # ### commands auto generated by Alembic - please adjust! ###
    op.drop_table('signal_status_events', schema='sourcing')
    op.drop_table('signal_evidence', schema='sourcing')
    op.drop_index('company_signals_source_item_id_domain_idx', table_name='company_signals', schema='sourcing')
    op.drop_table('company_signals', schema='sourcing')
    op.drop_table('signal_source_revisions', schema='sourcing')
    op.drop_table('signal_source_absences', schema='sourcing')
    op.drop_table('signal_provider_attempts', schema='sourcing')
    op.drop_table('signal_collection_states', schema='sourcing')
    op.drop_table('signal_source_items', schema='sourcing')
    op.drop_table('signal_runs', schema='sourcing')
    # ### end Alembic commands ###
    # The triggers went with their tables.
    op.execute("DROP FUNCTION sourcing.signal_history_guard()")
