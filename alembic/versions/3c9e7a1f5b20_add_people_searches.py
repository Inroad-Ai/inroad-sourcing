"""add people_searches

Revision ID: 3c9e7a1f5b20
Revises: eb88409ae188
Create Date: 2026-12-16 12:00:00.000000

The meet people journey's people searches: a "who to meet" brief from
inroad-api (no user id, no name) and the public people found for it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "3c9e7a1f5b20"
down_revision: Union[str, Sequence[str], None] = "eb88409ae188"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "people_searches",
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
        sa.Column("plan", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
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
            name="people_searches_status_check",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="people_searches_running_lease_check",
        ),
        sa.CheckConstraint(
            "caller_service ~ '^[a-z][a-z0-9-]{0,62}$'",
            name="people_searches_caller_service_check",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "caller_service", "request_id", name="people_searches_caller_request_id_key"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "people_searches_live_idx",
        "people_searches",
        ["status", "claim_expires_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("people_searches_live_idx", table_name="people_searches", schema=SCHEMA)
    op.drop_table("people_searches", schema=SCHEMA)
