"""add company_signals_feed_idx

Revision ID: 1a3baef27e6d
Revises: e813c966de57
Create Date: 2026-10-26 23:00:00.000000

The cross-company signal feed (GET /v1/company-signals/feed) pages by
(created_at, id); without an index every page sorts the whole table.
Sourcing schema only; no data changes.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "1a3baef27e6d"
down_revision: Union[str, Sequence[str], None] = "e813c966de57"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index(
        "company_signals_feed_idx",
        "company_signals",
        ["created_at", "id"],
        unique=False,
        schema="sourcing",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("company_signals_feed_idx", table_name="company_signals", schema="sourcing")
