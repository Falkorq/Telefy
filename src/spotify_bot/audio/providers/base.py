"""Provider protocol and shared helpers for audio acquisition."""

from __future__ import annotations

from pathlib import Path
from typing import Final, Protocol, runtime_checkable

from ...models import Track

AUDIO_EXTENSIONS: Final = frozenset(
    {".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aiff", ".aif", ".webm"}
)


@runtime_checkable
class AudioProvider(Protocol):
    """A best-effort source of a candidate audio file for one track."""

    name: str

    async def acquire(self, track: Track) -> Path | None:
        """Return a downloaded candidate path, or ``None`` when unavailable."""
        ...


def newest_audio_file(directory: Path) -> Path | None:
    """Newest audio file below ``directory``, including nested folders."""
    candidates = [
        path
        for path in Path(directory).rglob("*")
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path.stat().st_mtime_ns, str(path)))
