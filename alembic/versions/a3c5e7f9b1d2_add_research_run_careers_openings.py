"""add research_runs.careers_openings and progress

Revision ID: a3c5e7f9b1d2
Revises: fd146e6e420d
Create Date: 2026-11-02 14:00:00.000000

Openings read off a company's own careers page when its site links no job
board: a snapshot of that run (title, locations, page URL), not job board
state. progress: where a running run is (reading the site, the job board,
extracting), for the caller to show live. Sourcing schema only.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a3c5e7f9b1d2"
down_revision: Union[str, Sequence[str], None] = "fd146e6e420d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "research_runs",
        sa.Column("careers_openings", postgresql.JSONB(), nullable=True),
        schema="sourcing",
    )
    op.add_column(
        "research_runs",
        sa.Column("progress", postgresql.JSONB(), nullable=True),
        schema="sourcing",
    )


def downgrade() -> None:
    op.drop_column("research_runs", "progress", schema="sourcing")
    op.drop_column("research_runs", "careers_openings", schema="sourcing")
