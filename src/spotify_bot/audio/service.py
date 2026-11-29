"""Audio acquisition: indexed files first, then the provider chain."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ..db import Database
from ..models import AudioFile, Track
from ..spotify.matcher import (
    MAX_DURATION_DIFF_S,
    MatchStep,
    best_match,
    duration_diff_s,
    match_file,
)
from .analyze import analyze_file
from .providers.base import AudioProvider

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AcquiredAudio:
    """A verified audio file plus its indexed metadata row."""

    path: Path
    file: AudioFile


class AudioAcquirer:
    """Resolve a track to a verified file and index it in ``files``.

    A candidate returned by a provider is only accepted after ``analyze_file``
    and the matching cascade agree with the Spotify track. A candidate with a
    known duration more than three seconds off is rejected for normalized or
    fuzzy matches: that is how live/remix uploads sneak in. An exact ISRC match
    is authoritative and bypasses the duration guard, matching ``best_match``
    behavior for indexed files.
    """

    def __init__(
        self,
        db: Database,
        providers: Sequence[AudioProvider],
        inbox_dir: Path,
    ) -> None:
        self.db = db
        self.providers = list(providers)
        self.inbox_dir = Path(inbox_dir)

    async def acquire(self, track: Track) -> AcquiredAudio | None:
        files = [file for file in await self.db.get_files() if file.deleted_at is None]
        match = best_match(track, files)
        if match is not None and match.file.path.exists():
            return AcquiredAudio(path=match.file.path, file=match.file)

        for provider in self.providers:
            try:
                candidate = await provider.acquire(track)
            except Exception:
                logger.warning(
                    "audio provider %s failed for %s",
                    provider.name,
                    track.spotify_id,
                    exc_info=True,
                )
                continue
            if candidate is None:
                continue

            candidate = Path(candidate)
            if not candidate.exists():
                logger.warning(
                    "audio provider %s returned a missing file: %s",
                    provider.name,
                    candidate,
                )
                continue

            try:
                file = analyze_file(candidate)
            except Exception:
                logger.warning(
                    "rejecting unreadable audio candidate %s", candidate, exc_info=True
                )
                self._discard(candidate)
                continue

            match = match_file(track, file)
            if (
                match is not None
                and match.step is not MatchStep.ISRC
                and not _duration_acceptable(track, file)
            ):
                logger.warning(
                    "rejecting wrong-version candidate %s from %s: duration is %s seconds off",
                    candidate,
                    provider.name,
                    duration_diff_s(track, file),
                )
                match = None
            if match is None:
                logger.warning(
                    "rejecting audio candidate %s from %s: no match",
                    candidate,
                    provider.name,
                )
                self._discard(candidate)
                continue

            matched_file = replace(
                file,
                matched_spotify_id=track.spotify_id or None,
                source=provider.name,
            )
            await self.db.upsert_file(matched_file)
            return AcquiredAudio(path=matched_file.path, file=matched_file)

        return None

    def _discard(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("could not delete rejected audio candidate %s", path)


def _duration_acceptable(track: Track, file: AudioFile) -> bool:
    """Non-ISRC candidates must respect the 3s window when duration is known."""
    diff = duration_diff_s(track, file)
    return diff is None or diff <= MAX_DURATION_DIFF_S
