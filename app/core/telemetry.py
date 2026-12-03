"""Opt-in, error-only Sentry configuration for the sourcing service."""

from __future__ import annotations

from typing import TYPE_CHECKING

import sentry_sdk

from app.core.settings import settings

if TYPE_CHECKING:
    from sentry_sdk.types import Event, Hint


def _scrub_event(event: Event, _hint: Hint) -> Event | None:
    event.pop("request", None)
    event.pop("user", None)
    return event


def init_observability() -> None:
    dsn = settings.sentry_dsn.get_secret_value()
    if not dsn:
        return
    sentry_sdk.init(
        dsn=dsn,
        environment=settings.env,
        send_default_pii=False,
        traces_sample_rate=0.0,
        profiles_sample_rate=0.0,
        include_local_variables=False,
        before_send=_scrub_event,
    )
    sentry_sdk.set_tag("service", "inroad-sourcing")


def capture_exception(exc: BaseException) -> None:
    if settings.sentry_dsn.get_secret_value():
        sentry_sdk.capture_exception(exc)
