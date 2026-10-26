from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, Text, func, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.hn_schedule import PollKind
from app.domain.signal_outcomes import ProviderOutcome
from app.models.base import Base, in_list
from app.models.signal_collection_state import FAILURE_CODES

POLL_KINDS = tuple(kind.value for kind in PollKind)
POLL_OUTCOMES = tuple(
    outcome.value
    for outcome in (ProviderOutcome.SUCCEEDED, ProviderOutcome.PARTIAL, ProviderOutcome.FAILED)
)


class HnHiringThread(Base):
    """One monthly "Who is hiring?" thread and how far its intake got
    (DESIGN.md section 19). Progress, not history: the intake job updates
    it in place. `seen_item_ids` are the post ids already read, so a poll
    fetches only new ones; `final_pass_at` closes the thread."""

    __tablename__ = "hn_hiring_threads"

    thread_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    month: Mapped[date] = mapped_column(Date, nullable=False, unique=True)
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    seen_item_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), nullable=False, server_default=text("'{}'")
    )
    last_poll_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_poll_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # NULL while a poll runs, or when one died before recording its outcome.
    last_poll_outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_failure_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_pass_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("thread_id > 0", name="hn_hiring_threads_id_check"),
        CheckConstraint("extract(day FROM month) = 1", name="hn_hiring_threads_month_check"),
        CheckConstraint(
            f"last_poll_kind IS NULL OR {in_list('last_poll_kind', POLL_KINDS)}",
            name="hn_hiring_threads_kind_check",
        ),
        CheckConstraint(
            "(last_poll_kind IS NULL) = (last_poll_started_at IS NULL)",
            name="hn_hiring_threads_poll_pair_check",
        ),
        CheckConstraint(
            f"last_poll_outcome IS NULL OR {in_list('last_poll_outcome', POLL_OUTCOMES)}",
            name="hn_hiring_threads_outcome_check",
        ),
        CheckConstraint(
            f"last_failure_code IS NULL OR {in_list('last_failure_code', FAILURE_CODES)}",
            name="hn_hiring_threads_failure_code_check",
        ),
        CheckConstraint(
            "last_poll_outcome IS DISTINCT FROM 'succeeded' OR last_failure_code IS NULL",
            name="hn_hiring_threads_success_check",
        ),
        CheckConstraint(
            "final_pass_at IS NULL OR last_poll_kind = 'final'",
            name="hn_hiring_threads_final_check",
        ),
    )
