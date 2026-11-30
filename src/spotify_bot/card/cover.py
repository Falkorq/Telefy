"""Cover download cache and cover image preparation."""

from __future__ import annotations

import io
import logging
import math
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4
from PIL import Image, ImageDraw, ImageOps

from ..models import Track
from .fonts import px
from .icons import draw_icon
from .palette import MINT, PERIWINKLE, PRIMARY, SURFACE, TITLE, TONAL

_LOGGER = logging.getLogger(__name__)

COVER_TIMEOUT_S = 10.0


def _cache_name(spotify_id: str) -> str:
    safe = "".join(char if char.isalnum() or char in "-_" else "_" for char in spotify_id)
    return f"{safe or 'cover'}.jpg"


async def fetch_cover(track: Track, http: httpx.AsyncClient, cache_dir: Path) -> Path | None:
    """Return a cached cover path, downloading ``track.cover_url`` if needed.

    The cache file is ``<spotify_id>.jpg``. Errors never propagate: a missing
    cover must not block a post, so the caller receives ``None`` instead.
    """
    if not track.cover_url or not track.cover_url.strip():
        return None

    cache_dir = Path(cache_dir)
    target = cache_dir / _cache_name(track.spotify_id)
    try:
        if target.is_file() and target.stat().st_size > 0:
            return target
    except OSError:
        pass

    temp_path: Path | None = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        response = await http.get(track.cover_url, timeout=COVER_TIMEOUT_S, follow_redirects=True)
        response.raise_for_status()
        data = response.content
        if not data:
            _LOGGER.warning("empty cover response for %s", track.spotify_id)
            return None
        temp_path = cache_dir / f".{target.name}.{uuid4().hex}.tmp"
        temp_path.write_bytes(data)
        os.replace(temp_path, target)
        return target
    except Exception as exc:  # noqa: BLE001 - a cover failure must never break publishing
        _LOGGER.warning("could not fetch cover for %s: %s", track.spotify_id, exc)
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None


def extract_embedded_cover(
    audio_path: Path, cache_dir: Path, key: str
) -> Path | None:
    """Save embedded ID3/MP4/FLAC artwork for a manual drop.

    A manual file has no Spotify URL, but it often carries the album cover in
    its tags. The extracted image follows the same cache/validation rules as a
    downloaded cover and is never allowed to fail the publication.
    """
    audio_path = Path(audio_path)
    try:
        audio = mutagen.File(audio_path)
    except Exception as exc:  # noqa: BLE001 - unreadable tags must not block
        _LOGGER.warning("could not read tags for embedded cover %s: %s", audio_path, exc)
        return None
    if audio is None:
        return None

    data: bytes | None = None
    try:
        if isinstance(audio, MP4):
            tags: Any = audio.tags or {}
            covers = tags.get("covr")
            if covers:
                data = bytes(covers[0])
        elif isinstance(audio, FLAC):
            if audio.pictures:
                data = bytes(audio.pictures[0].data)
        elif isinstance(audio.tags, ID3):
            pictures = audio.tags.getall("APIC")
            if pictures:
                data = bytes(pictures[0].data)
    except Exception as exc:  # noqa: BLE001 - malformed artwork is optional
        _LOGGER.warning("could not extract embedded cover from %s: %s", audio_path, exc)
        return None

    if not data:
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
    except (OSError, ValueError) as exc:
        _LOGGER.warning("embedded cover in %s is not an image: %s", audio_path, exc)
        return None

    cache_dir = Path(cache_dir)
    target = cache_dir / _cache_name(key)
    temp_path: Path | None = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        temp_path = cache_dir / f".{target.name}.{uuid4().hex}.tmp"
        temp_path.write_bytes(data)
        os.replace(temp_path, target)
        return target
    except Exception as exc:  # noqa: BLE001 - cover extraction is best effort
        _LOGGER.warning("could not cache embedded cover for %s: %s", audio_path, exc)
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None


def load_cover(path: Path | None, size_px: int) -> Image.Image | None:
    """Load, square-crop and resize a cover; return None when unusable."""
    if path is None:
        return None
    try:
        with Image.open(path) as source:
            transposed = ImageOps.exif_transpose(source)
            squared = ImageOps.fit(
                transposed.convert("RGB"),
                (size_px, size_px),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            return squared
    except (OSError, ValueError) as exc:
        _LOGGER.warning("could not load cover %s: %s", path, exc)
        return None


def placeholder_cover(size_px: int) -> Image.Image:
    """Draw the no-cover placeholder: tonal surface with a music note."""
    image = Image.new("RGB", (size_px, size_px), TONAL)
    draw = ImageDraw.Draw(image)
    draw.ellipse((px(36), px(28), px(438), px(430)), fill=SURFACE)
    draw.ellipse((px(300), px(250), px(584), px(534)), fill=PERIWINKLE)
    draw.ellipse((px(250), px(300), px(455), px(505)), fill=MINT)
    wave: list[tuple[int, int]] = []
    for step in range(0, 521, 4):
        wave.append((px(step), px(300 + 34 * math.sin(step / 58))))
    draw.line(wave, fill=TITLE, width=px(12), joint="curve")
    draw_icon(draw, "music_note", 200, 200, 120, PRIMARY)
    return image
