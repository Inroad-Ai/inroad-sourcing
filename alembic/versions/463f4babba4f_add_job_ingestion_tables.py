"""add job ingestion tables

Revision ID: 463f4babba4f
Revises: 70aca5c4fdc9
Create Date: 2026-10-20 12:22:21.104486

PR #6: ATS job ingestion. Adds, all in the sourcing schema and all
additive:

- job_boards: the stable parent of a job set, identified by
  (provider, region, board_token_key). No company table - a company is not
  an entity sourcing owns yet.
- domain_job_boards: durable domain <-> board association with discovery
  provenance, so a partial crawl can never erase a valid link.
- job_board_scans: one row per applied (run, board) scan; the audit trail
  and the idempotency key. research_run_id is SET NULL on delete so job
  history outlives the run.
- job_postings: normalized jobs, unique per (board_id, external_id), with
  the timestamp/streak columns the lifecycle rules in app/db/job_ingest.py
  depend on.
- a nullable jobs_summary JSONB column on research_runs (per-board
  outcomes/counts only, never the jobs).

Indexes are limited to what a foreign key or a concrete query needs: the
job_postings unique key covers board_id lookups, domain_job_boards' primary
key covers lookups by domain, and the two board_id indexes serve joins and
cascade deletes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '463f4babba4f'
down_revision: Union[str, Sequence[str], None] = '70aca5c4fdc9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('job_boards',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('provider', sa.Text(), nullable=False),
    sa.Column('region', sa.Text(), nullable=False),
    sa.Column('board_token', sa.Text(), nullable=False),
    sa.Column('board_token_key', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('last_checked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_complete_scan_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_absence_evaluated_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("provider in ('greenhouse', 'lever', 'ashby')", name='job_boards_provider_check'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('provider', 'region', 'board_token_key', name='job_boards_provider_region_token_key'),
    schema='sourcing'
    )
    op.create_table('domain_job_boards',
    sa.Column('domain', sa.Text(), nullable=False),
    sa.Column('board_id', sa.UUID(), nullable=False),
    sa.Column('first_discovered_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_discovered_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_discovery_run_id', sa.UUID(), nullable=True),
    sa.Column('discovery_source', sa.Text(), nullable=False),
    sa.Column('discovered_from_url', sa.Text(), nullable=True),
    sa.CheckConstraint("discovery_source in ('careers_page_link', 'site_link')", name='domain_job_boards_discovery_source_check'),
    sa.ForeignKeyConstraint(['board_id'], ['sourcing.job_boards.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['last_discovery_run_id'], ['sourcing.research_runs.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('domain', 'board_id'),
    schema='sourcing'
    )
    op.create_index('domain_job_boards_board_id_idx', 'domain_job_boards', ['board_id'], unique=False, schema='sourcing')
    op.create_table('job_board_scans',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('board_id', sa.UUID(), nullable=False),
    sa.Column('research_run_id', sa.UUID(), nullable=True),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('outcome', sa.Text(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('stats', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("outcome in ('complete', 'incomplete', 'failed')", name='job_board_scans_outcome_check'),
    sa.ForeignKeyConstraint(['board_id'], ['sourcing.job_boards.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['research_run_id'], ['sourcing.research_runs.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('research_run_id', 'board_id', name='job_board_scans_research_run_id_board_id_key'),
    schema='sourcing'
    )
    op.create_index('job_board_scans_board_id_idx', 'job_board_scans', ['board_id'], unique=False, schema='sourcing')
    op.create_table('job_postings',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('board_id', sa.UUID(), nullable=False),
    sa.Column('external_id', sa.Text(), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('source_url', sa.Text(), nullable=False),
    sa.Column('locations', postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'"), nullable=False),
    sa.Column('workplace_type', sa.Text(), nullable=True),
    sa.Column('department', sa.Text(), nullable=True),
    sa.Column('employment_type', sa.Text(), nullable=True),
    sa.Column('posted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('provider_updated_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('description_text', sa.Text(), nullable=True),
    sa.Column('content_hash', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), server_default=sa.text("'open'"), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_checked_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('missed_scans', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('missed_since', sa.DateTime(timezone=True), nullable=True),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)", name='job_postings_closed_at_check'),
    sa.CheckConstraint("status in ('open', 'closed')", name='job_postings_status_check'),
    sa.CheckConstraint('missed_scans >= 0', name='job_postings_missed_scans_check'),
    sa.ForeignKeyConstraint(['board_id'], ['sourcing.job_boards.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('board_id', 'external_id', name='job_postings_board_id_external_id_key'),
    schema='sourcing'
    )
    op.add_column('research_runs', sa.Column('jobs_summary', postgresql.JSONB(astext_type=sa.Text()), nullable=True), schema='sourcing')


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('research_runs', 'jobs_summary', schema='sourcing')
    op.drop_table('job_postings', schema='sourcing')
    op.drop_index('job_board_scans_board_id_idx', table_name='job_board_scans', schema='sourcing')
    op.drop_table('job_board_scans', schema='sourcing')
    op.drop_index('domain_job_boards_board_id_idx', table_name='domain_job_boards', schema='sourcing')
    op.drop_table('domain_job_boards', schema='sourcing')
    op.drop_table('job_boards', schema='sourcing')
