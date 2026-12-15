"""add customer_searches

Revision ID: b7c4e2a9f1d3
Revises: a5e2c8b1d37f
Create Date: 2026-12-11 10:00:00.000000

The founder journey's customer search runs: a product brief from inroad-api
(no user id) and the competitors and customers found for it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7c4e2a9f1d3"
down_revision: Union[str, Sequence[str], None] = "a5e2c8b1d37f"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "customer_searches",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("caller_service", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("brief", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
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
            name="customer_searches_status_check",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="customer_searches_running_lease_check",
        ),
        sa.CheckConstraint(
            "caller_service ~ '^[a-z][a-z0-9-]{0,62}$'",
            name="customer_searches_caller_service_check",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "caller_service", "request_id", name="customer_searches_caller_request_id_key"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "customer_searches_live_idx",
        "customer_searches",
        ["status", "claim_expires_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("customer_searches_live_idx", table_name="customer_searches", schema=SCHEMA)
    op.drop_table("customer_searches", schema=SCHEMA)
