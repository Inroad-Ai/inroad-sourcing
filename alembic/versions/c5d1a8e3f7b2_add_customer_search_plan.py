"""customer_searches.plan: the search plan a search's first stage wrote

Revision ID: c5d1a8e3f7b2
Revises: b7c4e2a9f1d3
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c5d1a8e3f7b2"
down_revision: Union[str, Sequence[str], None] = "b7c4e2a9f1d3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "customer_searches",
        sa.Column("plan", postgresql.JSONB(), nullable=True),
        schema="sourcing",
    )


def downgrade() -> None:
    op.drop_column("customer_searches", "plan", schema="sourcing")
