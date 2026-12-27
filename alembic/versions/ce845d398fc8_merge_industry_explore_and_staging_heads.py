"""merge industry explore and staging heads

Revision ID: ce845d398fc8
Revises: dd892127b560, f3c8a1d9e2b4
Create Date: 2026-12-25 00:16:16.465094

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'ce845d398fc8'
down_revision: Union[str, Sequence[str], None] = ('dd892127b560', 'f3c8a1d9e2b4')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
