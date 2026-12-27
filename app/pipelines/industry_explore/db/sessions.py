from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from sqlalchemy.ext.asyncio import AsyncSession

# A new session per use: the job's own factory, or a test's.
Sessions = Callable[[], AbstractAsyncContextManager[AsyncSession]]
