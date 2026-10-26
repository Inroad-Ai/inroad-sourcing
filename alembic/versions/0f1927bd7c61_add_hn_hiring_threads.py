"""add hn_hiring_threads

Revision ID: 0f1927bd7c61
Revises: 5ec3c245aa50
Create Date: 2026-10-26 20:00:00.000000

One row per monthly Hacker News "Who is hiring?" thread and how far its
intake got (docs/signals/DESIGN.md section 19). New table only, in the
sourcing schema; it references nothing.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0f1927bd7c61"
down_revision: Union[str, Sequence[str], None] = "5ec3c245aa50"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "hn_hiring_threads"

_FAILURE_CODES = (
    "unsafe_url", "redirect_rejected", "response_too_large", "unsupported_content", "timeout",
    "network_error", "not_found", "rate_limited", "provider_unavailable", "unexpected_status",
    "rate_gate_unavailable", "robots_disallowed", "robots_unavailable", "malformed_content",
    "budget_exhausted", "deadline_exceeded", "item_limit_reached", "persist_failed",
    "ambiguous_identity", "unexpected_error",
)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} in ({', '.join(repr(value) for value in values)})"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        TABLE,
        sa.Column("thread_id", sa.BigInteger(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "seen_item_ids",
            postgresql.ARRAY(sa.BigInteger()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("last_poll_kind", sa.Text(), nullable=True),
        sa.Column("last_poll_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_poll_outcome", sa.Text(), nullable=True),
        sa.Column("last_failure_code", sa.Text(), nullable=True),
        sa.Column("final_pass_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("thread_id > 0", name="hn_hiring_threads_id_check"),
        sa.CheckConstraint("extract(day FROM month) = 1", name="hn_hiring_threads_month_check"),
        sa.CheckConstraint(
            "last_poll_kind IS NULL OR last_poll_kind in ('new_posts', 'final')",
            name="hn_hiring_threads_kind_check",
        ),
        sa.CheckConstraint(
            "(last_poll_kind IS NULL) = (last_poll_started_at IS NULL)",
            name="hn_hiring_threads_poll_pair_check",
        ),
        sa.CheckConstraint(
            "last_poll_outcome IS NULL OR last_poll_outcome in ('succeeded', 'partial', 'failed')",
            name="hn_hiring_threads_outcome_check",
        ),
        sa.CheckConstraint(
            f"last_failure_code IS NULL OR {_in_list('last_failure_code', _FAILURE_CODES)}",
            name="hn_hiring_threads_failure_code_check",
        ),
        sa.CheckConstraint(
            "last_poll_outcome IS DISTINCT FROM 'succeeded' OR last_failure_code IS NULL",
            name="hn_hiring_threads_success_check",
        ),
        sa.CheckConstraint(
            "final_pass_at IS NULL OR last_poll_kind = 'final'",
            name="hn_hiring_threads_final_check",
        ),
        sa.PrimaryKeyConstraint("thread_id"),
        sa.UniqueConstraint("month"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table(TABLE, schema=SCHEMA)
