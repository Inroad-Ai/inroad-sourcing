"""add company discovery runs

Revision ID: c4f1d2a9e7b3
Revises: 411a57ffb859
Create Date: 2026-10-24 12:00:00.000000

Public company discovery (app/services/company_discovery.py): one row per
request, same ownership, idempotency and claim-fencing model as
research_runs. New table only; no existing table changes.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c4f1d2a9e7b3"
down_revision: Union[str, Sequence[str], None] = "411a57ffb859"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "company_discovery_runs"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("caller_service", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("request", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("attempt", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status in ('pending', 'running', 'completed', 'failed')",
            name="company_discovery_runs_status_check",
        ),
        sa.CheckConstraint(
            "status <> 'running' OR claim_expires_at IS NOT NULL",
            name="company_discovery_runs_running_lease_check",
        ),
        sa.CheckConstraint(
            "caller_service ~ '^[a-z][a-z0-9-]{0,62}$'",
            name="company_discovery_runs_caller_service_check",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "caller_service", "request_id", name="company_discovery_runs_caller_request_id_key"
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "company_discovery_runs_live_idx",
        TABLE,
        ["status", "claim_expires_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("status IN ('pending', 'running')"),
    )


def downgrade() -> None:
    op.drop_index("company_discovery_runs_live_idx", table_name=TABLE, schema=SCHEMA)
    op.drop_table(TABLE, schema=SCHEMA)
