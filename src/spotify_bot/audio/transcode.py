"""Transcoding, tagging and quality helpers for Telegram-playable audio."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import MutableMapping
from pathlib import Path
from typing import Final, cast

import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TALB, TDRC, TIT2, TPE1, TSRC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from ..models import AudioFile, Track
from .analyze import analyze_file

logger = logging.getLogger(__name__)

PLAYABLE_SUFFIXES: Final = frozenset({".mp3", ".m4a"})
MIN_PLAYABLE_BITRATE: Final = 192_000
FALLBACK_BITRATES: Final = (256, 192, 128)
FFMPEG_TIMEOUT_S: Final = 600
_MEGABYTE: Final = 1024 * 1024
_CODEC_LABELS: Final = {
    "mp3": "MP3",
    "mpeg": "MP3",
    "aac": "AAC",
    "mp4": "AAC",
    "m4a": "AAC",
    "mp4a": "AAC",
}


class AudioTooLarge(RuntimeError):
    """Raised when even the lowest allowed bitrate exceeds the upload limit."""

    def __init__(self, path: Path, size_bytes: int, max_bytes: int) -> None:
        self.path = path
        self.size_bytes = size_bytes
        self.max_bytes = max_bytes
        super().__init__(
            f"audio file {path} is {size_bytes} bytes, above the {max_bytes} byte limit"
        )


class AudioTranscodeError(RuntimeError):
    """Raised when ffmpeg cannot produce a playable file."""


async def run_command(args: list[str], timeout_s: int) -> tuple[int, str, str]:
    """Run a command, returning ``(returncode, stdout, stderr)``.

    A timed-out process is killed and reported as return code ``124`` so
    callers can treat it as an ordinary failed provider attempt.
    """
    process = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_s)
    except TimeoutError:
        process.kill()
        await process.wait()
        return 124, "", f"command timed out after {timeout_s}s: {args[0]}"
    return (
        process.returncode if process.returncode is not None else -1,
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
    )


async def ensure_playable_audio(src: Path, max_mb: int, target_bitrate: int = 320) -> Path:
    """Return an MP3/M4A path that Telegram accepts and that fits ``max_mb``.

    A high-quality MP3/M4A under the size limit is returned as-is. Anything
    else is transcoded to M4A/AAC, lowering the bitrate through 256/192/128
    kbps when the first result is too large. Raises :class:`AudioTooLarge`
    when even 128 kbps does not fit.
    """
    src = Path(src)
    max_bytes = max_mb * _MEGABYTE
    bitrate = _source_bitrate(src)

    if (
        src.suffix.lower() in PLAYABLE_SUFFIXES
        and bitrate is not None
        and bitrate >= MIN_PLAYABLE_BITRATE
        and src.stat().st_size <= max_bytes
    ):
        return src

    attempts = [target_bitrate, *(rate for rate in FALLBACK_BITRATES if rate < target_bitrate)]
    previous: Path | None = None
    last_size = 0
    for attempt in attempts:
        output = _transcoded_path(src, attempt)
        await _encode_aac(src, output, attempt)
        last_size = output.stat().st_size
        if last_size <= max_bytes:
            if previous is not None and previous != output:
                previous.unlink(missing_ok=True)
            return output
        if previous is not None and previous != output:
            previous.unlink(missing_ok=True)
        previous = output

    raise AudioTooLarge(src, last_size, max_bytes)


def quality_label(file: AudioFile) -> str | None:
    """Human-readable quality, for example ``AAC 320`` or ``MP3 192``."""
    codec = (file.codec or "").lower()
    label = _CODEC_LABELS.get(codec)
    if label is None or file.bitrate is None or file.bitrate <= 0:
        return None
    return f"{label} {round(file.bitrate / 1000)}"


def tag_audio(path: Path, track: Track) -> None:
    """Write Spotify metadata into MP3, M4A or Vorbis tags.

    Tagging is best-effort: a broken or unsupported file is logged and the
    publishing job keeps going.
    """
    path = Path(path)
    try:
        audio = mutagen.File(path)
        if isinstance(audio, MP3):
            _tag_mp3(audio, track)
        elif isinstance(audio, MP4):
            _tag_mp4(audio, track)
        elif isinstance(audio, (FLAC, OggVorbis, OggOpus)):
            _tag_vorbis(audio, track)
        else:
            logger.warning("cannot tag unsupported audio file: %s", path)
            return
        audio.save()
    except Exception:
        logger.warning("failed to tag audio file %s", path, exc_info=True)


def _source_bitrate(path: Path) -> int | None:
    # Mutagen cannot read WebM/Opus-in-WebM downloads, and their bitrate is
    # irrelevant: only MP3/M4A can skip transcoding anyway.
    if path.suffix.lower() not in PLAYABLE_SUFFIXES:
        return None
    try:
        return analyze_file(path).bitrate
    except Exception:
        logger.warning("could not analyze audio bitrate for %s", path, exc_info=True)
        return None


def _transcoded_path(src: Path, bitrate: int) -> Path:
    return src.with_name(f"{src.stem}.aac{bitrate}.m4a")


async def _encode_aac(src: Path, output: Path, bitrate: int) -> None:
    output.unlink(missing_ok=True)
    args = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-vn",
        "-c:a",
        "aac",
        "-b:a",
        f"{bitrate}k",
        "-movflags",
        "+faststart",
        str(output),
    ]
    try:
        code, _, stderr = await run_command(args, FFMPEG_TIMEOUT_S)
    except OSError as exc:
        raise AudioTranscodeError(f"ffmpeg could not start: {exc}") from exc
    if code != 0 or not output.exists():
        detail = stderr.strip() or f"exit code {code}"
        raise AudioTranscodeError(f"ffmpeg failed for {src}: {detail}")


def _tag_mp3(audio: MP3, track: Track) -> None:
    if audio.tags is None:
        audio.add_tags()
    tags: ID3 | None = audio.tags
    if tags is None:
        return
    if track.title:
        tags.setall("TIT2", [TIT2(encoding=3, text=[track.title])])
    if track.artist:
        tags.setall("TPE1", [TPE1(encoding=3, text=[track.artist])])
    if track.album:
        tags.setall("TALB", [TALB(encoding=3, text=[track.album])])
    if track.year is not None:
        tags.setall("TDRC", [TDRC(encoding=3, text=[str(track.year)])])
    if track.isrc:
        tags.setall("TSRC", [TSRC(encoding=3, text=[track.isrc])])


def _tag_mp4(audio: MP4, track: Track) -> None:
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    if tags is None:
        return
    if track.title:
        tags["\xa9nam"] = [track.title]
    if track.artist:
        tags["\xa9ART"] = [track.artist]
    if track.album:
        tags["\xa9alb"] = [track.album]
    if track.year is not None:
        tags["\xa9day"] = [str(track.year)]
    if track.isrc:
        tags["----:com.apple.iTunes:ISRC"] = [MP4FreeForm(track.isrc.encode("utf-8"))]


def _tag_vorbis(audio: FLAC | OggVorbis | OggOpus, track: Track) -> None:
    if audio.tags is None:
        audio.add_tags()
    raw_tags = audio.tags
    if raw_tags is None:
        return
    tags = cast("MutableMapping[str, list[str]]", raw_tags)
    if track.title:
        tags["title"] = [track.title]
    if track.artist:
        tags["artist"] = [track.artist]
    if track.album:
        tags["album"] = [track.album]
    if track.year is not None:
        tags["date"] = [str(track.year)]
    if track.isrc:
        tags["isrc"] = [track.isrc]
