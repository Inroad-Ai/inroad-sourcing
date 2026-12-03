"""join admin and register intake migrations

Revision ID: 375dcc15daf7
Revises: d4e8f0a1b2c3, d8f1b6a24c97
Create Date: 2026-12-04 01:10:16.481874

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '375dcc15daf7'
down_revision: Union[str, Sequence[str], None] = ('d4e8f0a1b2c3', 'd8f1b6a24c97')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
