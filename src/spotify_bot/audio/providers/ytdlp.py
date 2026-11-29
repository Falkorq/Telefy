"""yt-dlp / YouTube provider."""

from __future__ import annotations

import logging
import shutil
import tempfile
from pathlib import Path

from ...models import Track
from ..transcode import run_command
from .base import newest_audio_file

logger = logging.getLogger(__name__)


class YtDlpProvider:
    """Search YouTube with yt-dlp and return the downloaded candidate."""

    name = "ytdlp"

    def __init__(
        self,
        tmp_dir: Path,
        cookies_file: Path | None = None,
        timeout_s: int = 180,
    ) -> None:
        self.tmp_dir = Path(tmp_dir)
        self.cookies_file = Path(cookies_file) if cookies_file is not None else None
        self.timeout_s = timeout_s
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    def build_args(self, track: Track, output_dir: Path | None = None) -> list[str]:
        """Build the documented yt-dlp command for one search query."""
        directory = Path(output_dir) if output_dir is not None else self.tmp_dir
        args = [
            "yt-dlp",
            "--no-playlist",
            "--no-progress",
            "--extract-audio",
            "--audio-format",
            "m4a",
            "--audio-quality",
            "0",
            "--output",
            f"{directory}/%(id)s.%(ext)s",
            "--print",
            "after_move:filepath",
        ]
        if self.cookies_file is not None:
            args.extend(["--cookies", str(self.cookies_file)])
        args.append(f"ytsearch1:{track.artist} - {track.title}")
        return args

    async def acquire(self, track: Track) -> Path | None:
        work_dir = Path(tempfile.mkdtemp(prefix="ytdlp-", dir=self.tmp_dir))
        args = self.build_args(track, work_dir)
        try:
            code, stdout, stderr = await run_command(args, self.timeout_s)
        except OSError as exc:
            logger.warning("yt-dlp could not start: %s", exc)
            shutil.rmtree(work_dir, ignore_errors=True)
            return None

        if code != 0:
            logger.warning("yt-dlp failed with code %s: %s", code, stderr.strip())
            shutil.rmtree(work_dir, ignore_errors=True)
            return None

        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        if lines:
            candidate = Path(lines[-1])
            if not candidate.is_absolute():
                candidate = work_dir / candidate
            if candidate.exists():
                return candidate

        fallback = newest_audio_file(work_dir)
        if fallback is None:
            logger.warning(
                "yt-dlp produced no audio file for %s - %s", track.artist, track.title
            )
            shutil.rmtree(work_dir, ignore_errors=True)
            return None
        return fallback
