"""Publication pause gate shared by the owner panel and the publisher."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from .db import Database

PAUSED_STATE_KEY = "control:paused"


class PublishPaused(RuntimeError):
    """Publication was paused before the first Telegram send."""


class PauseGate:
    """Serialize ``set_paused`` with the start of a Telegram send.

    The lock is held for the duration of ``send_post``. A pause action that
    arrives while a post is being sent waits for that send to finish, so the
    owner never sees a confirmed pause followed by another post from the same
    tick.
    """

    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = asyncio.Lock()

    async def _is_paused(self) -> bool:
        return await self.db.get_state(PAUSED_STATE_KEY, "0") == "1"

    async def is_paused(self) -> bool:
        return await self._is_paused()

    async def set_paused(self, paused: bool) -> None:
        async with self._lock:
            await self.db.set_state(PAUSED_STATE_KEY, "1" if paused else "0")

    @asynccontextmanager
    async def sending(self) -> AsyncIterator[None]:
        """Allow one Telegram send, or raise if publication is paused."""
        async with self._lock:
            if await self._is_paused():
                raise PublishPaused("публикация приостановлена")
            yield
