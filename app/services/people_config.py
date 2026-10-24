"""People flags and keyring, read from settings at the moment they are
needed (PR #8 Stage 5, docs/people/DESIGN.md section 11.2). The job and the
routes each call these when they run, never once at import, so turning a
flag off stops work that was queued while it was on.

Nothing here grants access: flags are evaluated only after a caller has
authenticated (app/core/service_auth), and no other flag - research, ATS,
signals - implies a people flag."""

from __future__ import annotations

from dataclasses import dataclass

from app.core.settings import Settings
from app.domain.people_outcomes import PeopleRunErrorCode
from app.domain.people_suppression import Keyring, KeyringError, SuppressionUnavailableError


@dataclass(frozen=True)
class PeopleFlags:
    collection: bool
    first_party: bool
    read: bool

    @classmethod
    def from_settings(cls, settings: Settings) -> PeopleFlags:
        return cls(
            collection=settings.people_collection_enabled is True,
            first_party=settings.people_provider_first_party_enabled is True,
            read=settings.people_read_enabled is True,
        )

    def collection_refusal(self) -> PeopleRunErrorCode | None:
        """Why a run may not collect now, or None. Both flags are needed."""
        if not self.collection:
            return PeopleRunErrorCode.COLLECTION_DISABLED
        if not self.first_party:
            return PeopleRunErrorCode.NO_PROVIDERS_ENABLED
        return None


def load_keyring(settings: Settings) -> Keyring:
    """The suppression keyring, parsed strictly; SuppressionUnavailableError
    (a code, never key material) if it is absent or refused. Callers must
    still check it covers the ledger (Keyring.require_versions)."""
    secret = settings.people_suppression_keys
    if secret is None:
        raise SuppressionUnavailableError(KeyringError.ABSENT)
    return Keyring.parse(secret.get_secret_value())
