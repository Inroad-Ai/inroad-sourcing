"""research run claim fencing

Revision ID: 411a57ffb859
Revises: 4961580509a4
Create Date: 2026-10-23 12:05:00.000000

Research runs get the people-run claim model (app/db/people_run.py):

- `attempt` is the fencing token. Every claim increments it in the same
  UPDATE that takes the run, so no two workers ever hold the same value.
- `claim_expires_at` is the lease, set and renewed from the database clock.
  A running run can be taken over only once it has passed.
- CHECK: a running run always has a lease. This also stops a pre-migration
  worker, whose claim does not set one, from taking any run.
- Partial indexes for the recovery sweep's two queries.

Runs already `running` when this applies get a lease that has already
expired, so recovery treats them as abandoned instead of waiting forever.
The downgrade only drops what this adds (attempt counters are lost).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "411a57ffb859"
down_revision: Union[str, Sequence[str], None] = "4961580509a4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "research_runs"


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column("attempt", sa.Integer(), nullable=False, server_default=sa.text("0")),
        schema=SCHEMA,
    )
    op.add_column(
        TABLE,
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        schema=SCHEMA,
    )
    op.execute(
        "UPDATE sourcing.research_runs SET claim_expires_at = clock_timestamp() "
        "WHERE status = 'running'"
    )
    op.create_check_constraint("research_runs_attempt_check", TABLE, "attempt >= 0", schema=SCHEMA)
    op.create_check_constraint(
        "research_runs_running_claim_check",
        TABLE,
        "status <> 'running' OR claim_expires_at IS NOT NULL",
        schema=SCHEMA,
    )
    op.create_index(
        "research_runs_running_claim_idx",
        TABLE,
        ["claim_expires_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "research_runs_pending_created_idx",
        TABLE,
        ["created_at"],
        schema=SCHEMA,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("research_runs_pending_created_idx", table_name=TABLE, schema=SCHEMA)
    op.drop_index("research_runs_running_claim_idx", table_name=TABLE, schema=SCHEMA)
    op.drop_constraint("research_runs_running_claim_check", TABLE, schema=SCHEMA, type_="check")
    op.drop_constraint("research_runs_attempt_check", TABLE, schema=SCHEMA, type_="check")
    op.drop_column(TABLE, "claim_expires_at", schema=SCHEMA)
    op.drop_column(TABLE, "attempt", schema=SCHEMA)
