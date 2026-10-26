"""add provider_item_time as a published-at source

Revision ID: 5ec3c245aa50
Revises: 370d96a80107
Create Date: 2026-10-26 18:00:00.000000

A Hacker News post's `time` is when it was posted, given by the site's own
API (docs/signals/DESIGN.md section 19). signal_source_revisions'
published-at-source CHECK gains `provider_item_time`. Sourcing schema only;
no data is rewritten. Downgrade fails while a row uses the new value.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "5ec3c245aa50"
down_revision: Union[str, Sequence[str], None] = "370d96a80107"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "signal_source_revisions"
NAME = "signal_source_revisions_published_source_check"
_BEFORE = ("json_ld_date_published", "meta_article_published_time", "feed_published", "time_element")
_AFTER = _BEFORE + ("provider_item_time",)


def _condition(values: tuple[str, ...]) -> str:
    listed = ", ".join(repr(value) for value in values)
    return f"published_at_source IS NULL OR published_at_source in ({listed})"


def _replace(values: tuple[str, ...]) -> None:
    op.drop_constraint(NAME, TABLE, schema=SCHEMA, type_="check")
    op.create_check_constraint(NAME, TABLE, _condition(values), schema=SCHEMA)


def upgrade() -> None:
    """Upgrade schema."""
    _replace(_AFTER)


def downgrade() -> None:
    """Downgrade schema."""
    _replace(_BEFORE)
