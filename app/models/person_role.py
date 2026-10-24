from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.people import MAX_TITLE_CHARS, RoleFunction, RoleSeniority
from app.models.base import Base, in_list

ROLE_FUNCTIONS = tuple(function.value for function in RoleFunction)
ROLE_SENIORITIES = tuple(seniority.value for seniority in RoleSeniority)


class PersonRole(Base):
    """A dated observation of a title for one affiliation. Several may exist;
    "current" is computed at read time. Labels describe the title's words
    (D2) and follow the newest observation with the lexicon version that
    produced them."""

    __tablename__ = "person_roles"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    affiliation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.person_affiliations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    title_key: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    function: Mapped[str] = mapped_column(Text, nullable=False)
    seniority: Mapped[str] = mapped_column(Text, nullable=False)
    lexicon_version: Mapped[str] = mapped_column(Text, nullable=False)
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("person_roles_affiliation_title_key", "affiliation_id", "title_key", unique=True),
        Index("person_roles_last_observed_idx", "last_observed_at"),
        CheckConstraint("title_key ~ '^[0-9a-f]{64}$'", name="person_roles_title_key_check"),
        CheckConstraint(
            f"char_length(title) BETWEEN 1 AND {MAX_TITLE_CHARS}", name="person_roles_title_check"
        ),
        CheckConstraint(in_list("function", ROLE_FUNCTIONS), name="person_roles_function_check"),
        CheckConstraint(
            in_list("seniority", ROLE_SENIORITIES), name="person_roles_seniority_check"
        ),
        CheckConstraint(
            "char_length(lexicon_version) BETWEEN 1 AND 16",
            name="person_roles_lexicon_version_check",
        ),
        CheckConstraint("first_observed_at <= last_observed_at", name="person_roles_window_check"),
    )
