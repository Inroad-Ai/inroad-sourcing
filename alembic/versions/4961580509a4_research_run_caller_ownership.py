"""research run caller ownership

Revision ID: 4961580509a4
Revises: 796520d6c692
Create Date: 2026-10-23 12:00:00.000000

A research run now belongs to the A-03 service that created it.

- `caller_service` (the verified token subject), backfilled to `inroad-api`:
  every run that exists predates caller identity, and `inroad-api` is the
  only service that has ever been on the research allow-list. Then NOT NULL,
  with the service-name alphabet the token subject is held to.
- Idempotency moves from `UNIQUE (request_id)` to
  `UNIQUE (caller_service, request_id)`: two callers can no longer collide
  on, or read each other's runs through, the same request id.
- `(caller_service, created_at)` index for per-caller lookups.

No run id changes and no row is deleted. The downgrade refuses, rather than
deleting or merging rows, if two callers have since used the same request id.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4961580509a4"
down_revision: Union[str, Sequence[str], None] = "796520d6c692"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "sourcing"
TABLE = "research_runs"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("caller_service", sa.Text(), nullable=True), schema=SCHEMA)
    op.execute(
        "UPDATE sourcing.research_runs SET caller_service = 'inroad-api' "
        "WHERE caller_service IS NULL"
    )
    op.alter_column(TABLE, "caller_service", nullable=False, schema=SCHEMA)
    op.create_check_constraint(
        "research_runs_caller_service_check",
        TABLE,
        "caller_service ~ '^[a-z][a-z0-9-]{0,62}$'",
        schema=SCHEMA,
    )
    op.create_unique_constraint(
        "research_runs_caller_request_id_key",
        TABLE,
        ["caller_service", "request_id"],
        schema=SCHEMA,
    )
    op.drop_constraint("research_runs_request_id_key", TABLE, schema=SCHEMA, type_="unique")
    op.create_index(
        "research_runs_caller_created_idx",
        TABLE,
        ["caller_service", "created_at"],
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM sourcing.research_runs
                GROUP BY request_id HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION
                    'research_runs: a request_id is used by more than one caller; '
                    'resolve those runs before downgrading (nothing was changed)';
            END IF;
        END
        $$;
        """
    )
    op.drop_index("research_runs_caller_created_idx", table_name=TABLE, schema=SCHEMA)
    op.create_unique_constraint(
        "research_runs_request_id_key", TABLE, ["request_id"], schema=SCHEMA
    )
    op.drop_constraint("research_runs_caller_request_id_key", TABLE, schema=SCHEMA, type_="unique")
    op.drop_constraint("research_runs_caller_service_check", TABLE, schema=SCHEMA, type_="check")
    op.drop_column(TABLE, "caller_service", schema=SCHEMA)
