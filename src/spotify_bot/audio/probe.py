"""ffprobe verification for downloaded audio candidates."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .transcode import run_command

FFPROBE_TIMEOUT_S = 30


@dataclass(frozen=True, kw_only=True)
class AudioProbe:
    codec: str | None
    bitrate: int | None
    duration_s: float | None
    sample_rate: int | None
    size: int | None


async def probe_audio(path: Path, timeout_s: int = FFPROBE_TIMEOUT_S) -> AudioProbe | None:
    """Read the actual audio stream with ffprobe, or ``None`` when unavailable."""
    path = Path(path)
    args = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    try:
        code, stdout, _ = await run_command(args, timeout_s)
    except OSError:
        return None
    if code != 0 or not stdout.strip():
        return None
    try:
        payload = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None

    streams = payload.get("streams")
    if not isinstance(streams, list):
        return None
    audio = next(
        (
            item
            for item in streams
            if isinstance(item, dict) and item.get("codec_type") == "audio"
        ),
        None,
    )
    if audio is None:
        return None

    format_info = payload.get("format")
    if not isinstance(format_info, dict):
        format_info = {}

    duration = _as_float(audio.get("duration"))
    if duration is None:
        duration = _as_float(format_info.get("duration"))
    bitrate = _as_int(audio.get("bit_rate"))
    if bitrate is None:
        bitrate = _as_int(format_info.get("bit_rate"))
    size = _as_int(format_info.get("size"))
    if size is None:
        try:
            size = path.stat().st_size
        except OSError:
            size = None

    return AudioProbe(
        codec=_as_str(audio.get("codec_name")),
        bitrate=bitrate,
        duration_s=duration,
        sample_rate=_as_int(audio.get("sample_rate")),
        size=size,
    )


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return None


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None
