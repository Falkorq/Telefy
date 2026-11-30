"""Audio metadata and stream analysis."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import cast

import mutagen
from mutagen import MutagenError

from ..models import AudioFile
from ..spotify.normalize import _text_value, extract_isrc


def analyze_file(path: Path, source: str = "local") -> AudioFile:
    """Read tags and stream information from an audio file.

    Raises ``ValueError`` when mutagen cannot recognize the file.
    """
    path = Path(path)
    try:
        audio = mutagen.File(path)
    except MutagenError as exc:
        raise ValueError(f"unsupported audio file: {path}") from exc
    if audio is None:
        raise ValueError(f"unsupported audio file: {path}")

    tags = cast("Mapping[str, object] | None", audio.tags)
    info = audio.info
    duration = getattr(info, "length", None)
    bitrate = getattr(info, "bitrate", None)
    sample_rate = getattr(info, "sample_rate", None)

    return AudioFile(
        path=path,
        isrc=extract_isrc(tags) if tags is not None else None,
        title=_tag_text(tags, "title", "TIT2", "\u00a9nam"),
        artist=_tag_text(tags, "artist", "TPE1", "\u00a9ART"),
        duration_s=float(duration) if duration is not None else None,
        codec=type(audio).__name__,
        bitrate=int(bitrate) if bitrate is not None else None,
        sample_rate=int(sample_rate) if sample_rate is not None else None,
        size=path.stat().st_size,
        source=source,
    )


def _tag_text(tags: Mapping[str, object] | None, *keys: str) -> str | None:
    """Return the first present tag among format-specific key aliases."""
    if tags is None:
        return None
    values: dict[str, object] = {}
    for key, value in tags.items():
        values[str(key).lower()] = value
    for key in keys:
        value = values.get(key.lower())
        if value is not None:
            text = _text_value(value)
            if text:
                return text
    return None
