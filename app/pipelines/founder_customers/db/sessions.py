from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from sqlalchemy.ext.asyncio import AsyncSession

# Opens one short session; the job passes the real one, tests their own.
Sessions = Callable[[], AbstractAsyncContextManager[AsyncSession]]
