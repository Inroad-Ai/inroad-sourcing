"""add product_reads

Revision ID: d8a3f6c2e941
Revises: 3c9e7a1f5b20
Create Date: 2026-12-17 10:00:00.000000

The founder journey's "Read my site": a founder's public website and the
product rows it suggests. No user id.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "d8a3f6c2e941"
down_revision: str | Sequence[str] | None = "3c9e7a1f5b20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "sourcing"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "product_reads",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("caller_service", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("website", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("attempt", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status in ('pending', 'running', 'completed', 'failed')",
            name="product_reads_status_check",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="product_reads_running_lease_check",
        ),
        sa.CheckConstraint(
            "caller_service ~ '^[a-z][a-z0-9-]{0,62}$'",
            name="product_reads_caller_service_check",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "caller_service", "request_id", name="product_reads_caller_request_id_key"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "product_reads_live_idx",
        "product_reads",
        ["status", "claim_expires_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("product_reads_live_idx", table_name="product_reads", schema=SCHEMA)
    op.drop_table("product_reads", schema=SCHEMA)
