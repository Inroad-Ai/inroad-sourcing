"""add thread_month as an event-date basis

Revision ID: e813c966de57
Revises: 0f1927bd7c61
Create Date: 2026-10-26 22:00:00.000000

A Hacker News hiring post is dated by the month its thread names ("Ask HN:
Who is hiring? (October 2026)"), with that title as the evidence
(docs/signals/DESIGN.md section 19). company_signals' event-date-basis CHECK
gains `thread_month`. Sourcing schema only; no data is rewritten.
Downgrade fails while a row uses the new value.
"""

from typing import Sequence, Union

from alembic import op

revision: str = "e813c966de57"
down_revision: Union[str, Sequence[str], None] = "0f1927bd7c61"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "company_signals"
NAME = "company_signals_event_date_basis_check"
_BEFORE = ("explicit_in_text", "relative_to_publication")
_AFTER = _BEFORE + ("thread_month",)


def _condition(values: tuple[str, ...]) -> str:
    listed = ", ".join(repr(value) for value in values)
    return f"event_date_basis IS NULL OR event_date_basis in ({listed})"


def _replace(values: tuple[str, ...]) -> None:
    op.drop_constraint(NAME, TABLE, schema=SCHEMA, type_="check")
    op.create_check_constraint(NAME, TABLE, _condition(values), schema=SCHEMA)


def upgrade() -> None:
    """Upgrade schema."""
    _replace(_AFTER)


def downgrade() -> None:
    """Downgrade schema."""
    _replace(_BEFORE)
