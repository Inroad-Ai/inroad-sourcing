"""job_postings: partial index for description retention

Revision ID: c9e1f3a5b7d2
Revises: b7d2e4f6a8c1
Create Date: 2026-11-05 18:00:00.000000

The daily retention sweep (app/db/job_retention.py) looks for postings that
still hold a description and were last seen before a cutoff. This partial
index covers exactly those rows - postings whose text was already cleared
drop out of it - so the sweep stays an index range scan however large the
table grows, and the index itself stays about as small as the set of open
jobs.

Built CONCURRENTLY, outside the migration transaction, so it never blocks
job ingestion's writes while it builds on a large table. IF NOT EXISTS
makes a rerun after an interrupted concurrent build safe (an interrupted
build leaves an INVALID index; drop it by hand before rerunning).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c9e1f3a5b7d2"
down_revision: Union[str, Sequence[str], None] = "b7d2e4f6a8c1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "job_postings"
NAME = "job_postings_retention_idx"


def upgrade() -> None:
    """Upgrade schema."""
    with op.get_context().autocommit_block():
        op.create_index(
            NAME,
            TABLE,
            ["last_seen_at"],
            schema=SCHEMA,
            postgresql_where=sa.text("description_text IS NOT NULL"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    """Downgrade schema."""
    with op.get_context().autocommit_block():
        op.drop_index(
            NAME,
            table_name=TABLE,
            schema=SCHEMA,
            postgresql_concurrently=True,
            if_exists=True,
        )
