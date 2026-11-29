"""Cover download cache and cover image preparation."""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from uuid import uuid4

import httpx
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
