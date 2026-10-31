from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import Date, DateTime, Index, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class UkLicensedSponsor(Base):
    """One row of the UK register of licensed sponsors (workers), replaced
    whole on each refresh. Public data under the Open Government Licence."""

    __tablename__ = "uk_licensed_sponsors"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    organisation_name: Mapped[str] = mapped_column(Text, nullable=False)
    name_keys: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    town: Mapped[str | None] = mapped_column(Text, nullable=True)
    county: Mapped[str | None] = mapped_column(Text, nullable=True)
    type_rating: Mapped[str | None] = mapped_column(Text, nullable=True)
    route: Mapped[str | None] = mapped_column(Text, nullable=True)
    register_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    loaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("uk_licensed_sponsors_name_keys_idx", "name_keys", postgresql_using="gin"),
    )
