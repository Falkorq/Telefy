"""Streamrip (Tidal/Qobuz/Deezer) provider, best-effort and optional."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from ...models import Track
from ..transcode import run_command
from .base import AUDIO_EXTENSIONS

logger = logging.getLogger(__name__)

UrlLookup = Callable[[Track], Awaitable[list[str]]]


class StreamripProvider:
    """Download from Tidal/Qobuz/Deezer URLs resolved elsewhere (Odesli)."""

    name = "streamrip"

    def __init__(
        self,
        tmp_dir: Path,
        config_path: Path | None = None,
        urls_for_track: UrlLookup | None = None,
        *,
        links: UrlLookup | None = None,
        timeout_s: int = 600,
    ) -> None:
        self.tmp_dir = Path(tmp_dir)
        self.config_path = Path(config_path) if config_path is not None else None
        # ``links`` is the historical name from the plan snippets; keep it as
        # an alias so either wiring compiles.
        self.urls_for_track = urls_for_track if urls_for_track is not None else links
        self.timeout_s = timeout_s
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    async def acquire(self, track: Track) -> Path | None:
        if self.config_path is None or self.urls_for_track is None:
            return None

        try:
            urls = await self.urls_for_track(track)
        except Exception:
            logger.warning(
                "could not resolve streamrip URLs for %s", track.spotify_id, exc_info=True
            )
            return None

        for url in urls:
            if not url:
                continue
            started_ns = time.time_ns()
            before = {path for path in self.tmp_dir.rglob("*") if path.is_file()}
            args = [
                "rip",
                "--config-path",
                str(self.config_path),
                "--no-db",
                "--no-progress",
                "-f",
                str(self.tmp_dir),
                "url",
                url,
            ]
            try:
                code, _, stderr = await run_command(args, self.timeout_s)
            except OSError as exc:
                logger.warning("streamrip could not start: %s", exc)
                return None

            if code != 0:
                logger.warning(
                    "streamrip failed for %s with code %s: %s", url, code, stderr.strip()
                )
                continue

            candidate = self._newest_download(started_ns, before)
            if candidate is not None:
                return candidate
            logger.warning("streamrip produced no audio file for %s", url)

        return None

    def _newest_download(self, started_ns: int, before: set[Path]) -> Path | None:
        candidates = [
            path
            for path in self.tmp_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in AUDIO_EXTENSIONS
            and (path not in before or path.stat().st_mtime_ns >= started_ns)
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda path: (path.stat().st_mtime_ns, str(path)))
