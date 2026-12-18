"""add industry explore tables

Revision ID: a3c7e9f1b2d4
Revises: f1b6d3a8c5e2
Create Date: 2026-12-15 12:00:00.000000

Industry Explore (app/pipelines/industry_explore/): the daily refresh of
each industry and the package it publishes, the shared company list it
reads, and the label the sort step gave each company. Public data only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a3c7e9f1b2d4"
down_revision: Union[str, Sequence[str], None] = "f1b6d3a8c5e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
_NOW = sa.text("now()")


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "industry_refreshes",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("industry_slug", sa.Text(), nullable=False),
        sa.Column("run_date", sa.Date(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("attempt", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("totals", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("publish_state", sa.Text(), nullable=True),
        sa.Column("hold_reason", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status in ('pending', 'running', 'completed', 'failed')",
            name="industry_refreshes_status_check",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="industry_refreshes_running_lease_check",
        ),
        sa.CheckConstraint(
            "publish_state IS NULL OR publish_state in ('published', 'held')",
            name="industry_refreshes_publish_state_check",
        ),
        sa.CheckConstraint(
            "(publish_state = 'published') = (version IS NOT NULL)",
            name="industry_refreshes_version_check",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "industry_slug", "run_date", name="industry_refreshes_industry_day_key"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "industry_refreshes_version_key",
        "industry_refreshes",
        ["industry_slug", "version"],
        unique=True,
        schema=SCHEMA,
        postgresql_where=sa.text("version IS NOT NULL"),
    )
    op.create_index(
        "industry_refreshes_live_idx",
        "industry_refreshes",
        ["status", "claim_expires_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )

    op.create_table(
        "industry_companies_raw",
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("description_source", sa.Text(), nullable=True),
        sa.Column("description_url", sa.Text(), nullable=True),
        sa.Column("hints", sa.Text(), nullable=True),
        sa.Column(
            "sources",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'"),
            nullable=False,
        ),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("site_status", sa.Text(), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.CheckConstraint(
            "site_status IS NULL OR site_status in ('ok', 'unreadable')",
            name="industry_companies_raw_site_status_check",
        ),
        sa.PrimaryKeyConstraint("domain"),
        schema=SCHEMA,
    )

    op.create_table(
        "industry_labels",
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("verdict", sa.Text(), nullable=False),
        sa.Column("industry_slug", sa.Text(), nullable=True),
        sa.Column("sub_industry", sa.Text(), nullable=True),
        sa.Column("problem", sa.Text(), nullable=True),
        sa.Column("one_line", sa.Text(), nullable=True),
        sa.Column("quote", sa.Text(), nullable=True),
        sa.Column("quote_url", sa.Text(), nullable=True),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("labeled_at", sa.DateTime(timezone=True), server_default=_NOW, nullable=False),
        sa.CheckConstraint(
            "verdict in ('accepted', 'none', 'rejected')", name="industry_labels_verdict_check"
        ),
        sa.CheckConstraint(
            "verdict <> 'accepted' OR (industry_slug IS NOT NULL AND quote IS NOT NULL)",
            name="industry_labels_accepted_check",
        ),
        sa.PrimaryKeyConstraint("domain"),
        schema=SCHEMA,
    )
    op.create_index(
        "industry_labels_industry_idx",
        "industry_labels",
        ["industry_slug"],
        schema=SCHEMA,
        postgresql_where=sa.text("verdict = 'accepted'"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("industry_labels_industry_idx", table_name="industry_labels", schema=SCHEMA)
    op.drop_table("industry_labels", schema=SCHEMA)
    op.drop_table("industry_companies_raw", schema=SCHEMA)
    op.drop_index("industry_refreshes_live_idx", table_name="industry_refreshes", schema=SCHEMA)
    op.drop_index("industry_refreshes_version_key", table_name="industry_refreshes", schema=SCHEMA)
    op.drop_table("industry_refreshes", schema=SCHEMA)
