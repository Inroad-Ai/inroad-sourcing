from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.signal_lifecycle import InvalidationReason, SignalLifecycleStatus
from app.domain.signals import (
    MAX_CLAIM_SUBJECT_CHARS,
    MAX_COUNTERPARTY_CHARS,
    MAX_DESCRIPTION_CHARS,
    MAX_TITLE_CHARS,
    ROLES_BY_TYPE,
    ClaimSource,
    DatePrecision,
    EventDateBasis,
    EvidenceCheck,
    IndependentVerification,
    ParticipantBasis,
    PublisherRelation,
    SignalType,
)
from app.models.base import Base, in_list


def _values(enum: type[StrEnum]) -> tuple[str, ...]:
    return tuple(member.value for member in enum)


SIGNAL_TYPES = _values(SignalType)
PUBLISHER_RELATIONS = _values(PublisherRelation)
# NOT_ESTABLISHED is deliberately not storable: such an item is no signal.
PARTICIPANT_BASES = tuple(
    basis.value for basis in ParticipantBasis if basis is not ParticipantBasis.NOT_ESTABLISHED
)
CLAIM_SOURCES = _values(ClaimSource)
EVIDENCE_CHECKS = _values(EvidenceCheck)
VERIFICATIONS = _values(IndependentVerification)
DATE_PRECISIONS = _values(DatePrecision)
EVENT_DATE_BASES = _values(EventDateBasis)
LIFECYCLE_STATUSES = _values(SignalLifecycleStatus)
INVALIDATION_REASONS = _values(InvalidationReason)


def _role_rule() -> str:
    """claim_role is required (from the right set) for two-sided types and
    forbidden for every other type - app.domain.signals.ROLES_BY_TYPE."""
    clauses = [
        f"(signal_type = '{signal_type.value}' AND "
        f"{in_list('claim_role', tuple(sorted(role.value for role in roles)))})"
        for signal_type, roles in ROLES_BY_TYPE.items()
    ]
    two_sided = tuple(signal_type.value for signal_type in ROLES_BY_TYPE)
    clauses.append(f"(NOT {in_list('signal_type', two_sided)} AND claim_role IS NULL)")
    return " OR ".join(clauses)


class CompanySignal(Base):
    """One claim from one source item about one company - identity
    (domain, signal_type, source_item_id, claim_key), source-level only.
    The descriptive columns are the order-safe head: they follow the newest
    observation of the claim. Lifecycle changes are written only with an
    audit row in signal_status_events (app/db/signal_lifecycle.py). Never
    deleted: evidence and audit rows reference it with RESTRICT."""

    __tablename__ = "company_signals"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    domain: Mapped[str] = mapped_column(Text, nullable=False)
    signal_type: Mapped[str] = mapped_column(Text, nullable=False)
    claim_role: Mapped[str | None] = mapped_column(Text, nullable=True)
    claim_key: Mapped[str] = mapped_column(Text, nullable=False)
    claim_subject: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    source_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_source_items.id", ondelete="RESTRICT"),
        nullable=False,
    )
    # The revision the head columns came from (composite FK below keeps it
    # a revision of this signal's own item).
    current_revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    counterparty: Mapped[str | None] = mapped_column(Text, nullable=True)
    publisher_relation: Mapped[str] = mapped_column(Text, nullable=False)
    participant_basis: Mapped[str] = mapped_column(Text, nullable=False)
    matched_alias: Mapped[str | None] = mapped_column(Text, nullable=True)
    company_site: Mapped[str | None] = mapped_column(Text, nullable=True)
    claim_source: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_check: Mapped[str] = mapped_column(Text, nullable=False)
    independent_verification: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'unverified'")
    )
    event_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    event_date_precision: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_date_basis: Mapped[str | None] = mapped_column(Text, nullable=True)
    event_date_evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    classifier_version: Mapped[str] = mapped_column(Text, nullable=False)
    lifecycle_status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'active'")
    )
    invalidation_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    lifecycle_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # first/last observation in which the claim was present.
    first_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("sourcing.signal_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(in_list("signal_type", SIGNAL_TYPES), name="company_signals_type_check"),
        CheckConstraint(_role_rule(), name="company_signals_role_check"),
        CheckConstraint("claim_key ~ '^[0-9a-f]{32}$'", name="company_signals_claim_key_check"),
        CheckConstraint(
            f"char_length(claim_subject) <= {MAX_CLAIM_SUBJECT_CHARS}",
            name="company_signals_claim_subject_check",
        ),
        CheckConstraint(
            f"char_length(title) BETWEEN 1 AND {MAX_TITLE_CHARS}",
            name="company_signals_title_check",
        ),
        CheckConstraint(
            f"description IS NULL OR char_length(description) <= {MAX_DESCRIPTION_CHARS}",
            name="company_signals_description_check",
        ),
        CheckConstraint(
            f"counterparty IS NULL OR char_length(counterparty) <= {MAX_COUNTERPARTY_CHARS}",
            name="company_signals_counterparty_check",
        ),
        CheckConstraint(
            in_list("publisher_relation", PUBLISHER_RELATIONS),
            name="company_signals_publisher_relation_check",
        ),
        CheckConstraint(
            in_list("participant_basis", PARTICIPANT_BASES),
            name="company_signals_participant_basis_check",
        ),
        CheckConstraint(
            in_list("claim_source", CLAIM_SOURCES), name="company_signals_claim_source_check"
        ),
        CheckConstraint(
            in_list("evidence_check", EVIDENCE_CHECKS), name="company_signals_evidence_check_check"
        ),
        CheckConstraint(
            in_list("independent_verification", VERIFICATIONS),
            name="company_signals_verification_check",
        ),
        # Provenance invariants (app.domain.signals) the database can see
        # within one row.
        CheckConstraint(
            "(publisher_relation = 'first_party') = (claim_source = 'company_statement')",
            name="company_signals_claim_source_relation_check",
        ),
        CheckConstraint(
            "participant_basis <> 'first_person_statement' OR publisher_relation = 'first_party'",
            name="company_signals_first_person_check",
        ),
        CheckConstraint(
            "participant_basis <> 'named_subject' OR matched_alias IS NOT NULL",
            name="company_signals_named_subject_check",
        ),
        CheckConstraint(
            "publisher_relation <> 'first_party' OR company_site IS NOT NULL",
            name="company_signals_first_party_site_check",
        ),
        CheckConstraint(
            "(event_date IS NULL) = (event_date_precision IS NULL) "
            "AND (event_date IS NULL) = (event_date_basis IS NULL) "
            "AND (event_date IS NULL) = (event_date_evidence IS NULL)",
            name="company_signals_event_date_check",
        ),
        CheckConstraint(
            f"event_date_precision IS NULL OR {in_list('event_date_precision', DATE_PRECISIONS)}",
            name="company_signals_event_date_precision_check",
        ),
        CheckConstraint(
            f"event_date_basis IS NULL OR {in_list('event_date_basis', EVENT_DATE_BASES)}",
            name="company_signals_event_date_basis_check",
        ),
        CheckConstraint(
            in_list("lifecycle_status", LIFECYCLE_STATUSES),
            name="company_signals_lifecycle_status_check",
        ),
        CheckConstraint(
            f"invalidation_reason IS NULL OR "
            f"{in_list('invalidation_reason', INVALIDATION_REASONS)}",
            name="company_signals_invalidation_reason_check",
        ),
        CheckConstraint(
            "(lifecycle_status = 'invalidated') = (invalidation_reason IS NOT NULL)",
            name="company_signals_lifecycle_pair_check",
        ),
        CheckConstraint(
            "first_observed_at <= last_observed_at", name="company_signals_observed_check"
        ),
        ForeignKeyConstraint(
            ["current_revision_id", "source_item_id"],
            [
                "sourcing.signal_source_revisions.id",
                "sourcing.signal_source_revisions.source_item_id",
            ],
            ondelete="RESTRICT",
            name="company_signals_current_revision_fkey",
        ),
        UniqueConstraint(
            "domain",
            "signal_type",
            "source_item_id",
            "claim_key",
            name="company_signals_identity_key",
        ),
        UniqueConstraint("id", "source_item_id", name="company_signals_id_item_key"),
        # "This domain's signals from this item" - claim-absence and removal
        # processing; also serves the source_item_id FK.
        Index("company_signals_source_item_id_domain_idx", "source_item_id", "domain"),
        # The read endpoint's keyset pagination: a domain's signals, newest
        # discovered first (GET /v1/company-signals).
        Index(
            "company_signals_domain_read_idx",
            "domain",
            text("first_observed_at DESC"),
            text("id DESC"),
        ),
        # The cross-company feed's keyset, oldest written first
        # (GET /v1/company-signals/feed).
        Index("company_signals_feed_idx", "created_at", "id"),
    )
