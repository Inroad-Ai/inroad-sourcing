"""Reading the suppression ledger (PR #8, D18). Writes happen only inside
sourcing.people_erase (app/db/people_privacy.py); the runtime role can only
read. Matching itself is the pure app/domain/people_suppression module -
this module just loads the rows a check needs."""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import func, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.people_suppression import (
    SuppressionKey,
    SuppressionKind,
    SuppressionSet,
)
from app.models.people_suppression import PeopleSuppressionRow as Row

# The people write lock. Batches hold it shared; erasure and retention hold
# it exclusive inside their definer functions (the migration's LOCK_ID - a
# test holds them equal). A batch therefore never interleaves with an
# erasure or a purge: whichever commits first, the other sees its result.
PEOPLE_WRITE_LOCK = 7365000108


async def versions_in_use(db: AsyncSession) -> set[int]:
    """Every key version present in the ledger. A keyring that lacks one of
    them must refuse (Keyring.require_versions) - fail closed."""
    rows = await db.scalars(select(Row.key_version).where(Row.key_version.is_not(None)).distinct())
    return {int(version) for version in rows if version is not None}


async def load_matches(db: AsyncSession, keys: Iterable[SuppressionKey]) -> SuppressionSet:
    """The subset of `keys` present in the ledger, as a SuppressionSet."""
    domains: set[str] = set()
    macs: set[tuple[SuppressionKind, int, str]] = set()
    for key in keys:
        if key.kind is SuppressionKind.DOMAIN:
            assert key.domain is not None
            domains.add(key.domain)
        else:
            assert key.key_version is not None and key.key_hmac is not None
            macs.add((key.kind, key.key_version, key.key_hmac))
    found_domains: set[str] = set()
    if domains:
        found_domains = set(
            await db.scalars(
                select(Row.domain).where(Row.kind == "domain", Row.domain.in_(sorted(domains)))
            )
        )
    found_macs: set[tuple[SuppressionKind, int, str]] = set()
    if macs:
        rows = await db.execute(
            select(Row.kind, Row.key_version, Row.key_hmac).where(
                tuple_(Row.kind, Row.key_version, Row.key_hmac).in_(
                    [(kind.value, version, mac) for kind, version, mac in sorted(macs)]
                )
            )
        )
        found_macs = {(SuppressionKind(r.kind), r.key_version, r.key_hmac) for r in rows}
    return SuppressionSet(domains=frozenset(found_domains), macs=frozenset(found_macs))


async def domain_suppressed(db: AsyncSession, domain: str) -> bool:
    found = await db.scalar(
        select(func.count()).select_from(Row).where(Row.kind == "domain", Row.domain == domain)
    )
    return bool(found)


async def retirement_rows(db: AsyncSession) -> list[tuple[UUID, int]]:
    """(subject_id, key_version) for every HMAC row: the input to
    app.domain.people_suppression.retirable_versions."""
    rows = await db.execute(
        select(Row.subject_id, Row.key_version).where(Row.key_version.is_not(None))
    )
    return [(r.subject_id, r.key_version) for r in rows]


async def take_shared_write_lock(db: AsyncSession) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock_shared(:id)"), {"id": PEOPLE_WRITE_LOCK})
