"""job_postings: full-text search index for customer search

Revision ID: d4b8e2f6a1c9
Revises: c5d1a8e3f7b2
Create Date: 2026-12-12 05:00:00.000000

Customer search (app/db/customer_leads.py) looks for a founder's need
phrases and competitor names in the title and text of open job posts.
Without an index every phrase re-reads every open post (about 11 s each on
5,000 posts); this GIN index over the same expression, open posts only,
makes each phrase an index lookup. The expression must stay identical to
app/models/job_posting.SEARCH_DOCUMENT, which the query uses.

Built CONCURRENTLY, outside the migration transaction, so it never blocks
job ingestion's writes while it builds. IF NOT EXISTS makes a rerun after
an interrupted build safe (an interrupted build leaves an INVALID index;
drop it by hand before rerunning).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d4b8e2f6a1c9"
down_revision: Union[str, Sequence[str], None] = "c5d1a8e3f7b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "job_postings"
NAME = "job_postings_search_idx"
DOCUMENT = "to_tsvector('english'::regconfig, title || ' ' || coalesce(description_text, ''))"


def upgrade() -> None:
    """Upgrade schema."""
    with op.get_context().autocommit_block():
        op.create_index(
            NAME,
            TABLE,
            [sa.text(DOCUMENT)],
            schema=SCHEMA,
            postgresql_using="gin",
            postgresql_where=sa.text("status = 'open'"),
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
