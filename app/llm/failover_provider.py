"""A provider that falls back to a second one when the first is out of
service. A free-tier key runs dry (429, daily or per-minute) or a provider has
a bad hour; research should then finish on the other key instead of failing.

Only "the provider is unavailable" errors move to the fallback: rate limit,
timeout, a provider error, a bad key. A model that answered badly (truncated,
invalid, blocked) or a run that spent its budget is not a provider outage, so
those propagate as before. After the primary fails, it is skipped for
`cooldown_seconds`, so a run does not spend a call per document finding out
again. Both providers share the run's LLMCallBudget, so failover never raises
the cap."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from app.domain.llm import (
    LLMAuthenticationError,
    LLMError,
    LLMInputTooLargeError,
    LLMProviderError,
    LLMRateLimitError,
    LLMStructuredResult,
    LLMTimeoutError,
    SchemaT,
    StructuredLLMProvider,
)

logger = logging.getLogger(__name__)

_FAILOVER_ERRORS = (LLMRateLimitError, LLMTimeoutError, LLMProviderError, LLMAuthenticationError)


def should_fail_over(exc: LLMError) -> bool:
    # Too-large input is the request's fault: another provider would refuse it too.
    return isinstance(exc, _FAILOVER_ERRORS) and not isinstance(exc, LLMInputTooLargeError)


class FailoverProvider:
    def __init__(
        self,
        primary: StructuredLLMProvider,
        fallback: StructuredLLMProvider,
        *,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._primary_down_until = 0.0
        self.primary_name = str(getattr(primary, "name", "primary"))
        self.fallback_name = str(getattr(fallback, "name", "fallback"))
        self.name = self.primary_name

    async def generate_structured(
        self, *, system_prompt: str, source_data: str, schema: type[SchemaT]
    ) -> LLMStructuredResult:
        if self._clock() >= self._primary_down_until:
            try:
                return await self._primary.generate_structured(
                    system_prompt=system_prompt, source_data=source_data, schema=schema
                )
            except LLMError as exc:
                if not should_fail_over(exc):
                    raise
                self._primary_down_until = self._clock() + self._cooldown
                logger.warning(
                    "llm.failover",
                    extra={
                        "extra_fields": {
                            "from_provider": self.primary_name,
                            "to_provider": self.fallback_name,
                            "reason": type(exc).__name__,
                        }
                    },
                )
        return await self._fallback.generate_structured(
            system_prompt=system_prompt, source_data=source_data, schema=schema
        )
