"""Local provider: reuse a file that is already indexed and matches the track."""

from __future__ import annotations

from pathlib import Path

from ...db import Database
from ...models import Track
from ...spotify.matcher import best_match


class LocalProvider:
    """Look for a matching audio file in the ``files`` table."""

    name = "local"

    def __init__(self, db: Database) -> None:
        self.db = db

    async def acquire(self, track: Track) -> Path | None:
        files = [file for file in await self.db.get_files() if file.deleted_at is None]
        result = best_match(track, files)
        if result is None:
            return None
        path = result.file.path
        return path if path.exists() else None
