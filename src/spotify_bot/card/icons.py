"""Material Symbols Rounded icons with vector fallbacks.

Icon coordinates and sizes are logical (1440x1080) pixels; drawing is scaled to
the 2x canvas internally. Material Symbols is optional at runtime: if the font
or a codepoint is missing, a hand-drawn vector shape keeps the card renderable.
"""

from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path

from PIL import ImageDraw, ImageFont

from .fonts import get_fonts_dir, load_font, px

_LOGGER = logging.getLogger(__name__)

MATERIAL_FONT_FILE = "MaterialSymbolsRounded.ttf"
CODEPOINTS_FILE = "material_symbols_codepoints.json"
_FILLED_NAMES = {"favorite"}


@lru_cache(maxsize=128)
def _icon_font(path: str, size: int, filled: bool) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(path, size)
    if filled:
        try:
            font.set_variation_by_axes([1, 0, 24, 400])
        except (OSError, ValueError):
            _LOGGER.debug("Material Symbols does not expose a Fill axis")
    return font


@lru_cache(maxsize=4)
def _codepoints(path: str) -> dict[str, int]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    result: dict[str, int] = {}
    for name, value in raw.items():
        try:
            result[str(name)] = int(value)
        except (TypeError, ValueError):
            continue
    return result


def _material_glyph(name: str, size: int) -> tuple[ImageFont.FreeTypeFont, int] | None:
    fonts_dir = get_fonts_dir()
    font_path = fonts_dir / MATERIAL_FONT_FILE
    if not font_path.is_file():
        return None
    codepoint = _codepoints(str(fonts_dir / CODEPOINTS_FILE)).get(name)
    if codepoint is None:
        return None
    try:
        font = _icon_font(str(font_path), size, name in _FILLED_NAMES)
    except OSError:
        _LOGGER.debug("could not load Material Symbols font at %s", font_path)
        return None
    return font, codepoint


def _rounded_rect(
    draw: ImageDraw.ImageDraw,
    box: tuple[float, float, float, float],
    radius: float,
    *,
    fill: str | None = None,
    outline: str | None = None,
    width: float = 1.6,
) -> None:
    draw.rounded_rectangle(
        (px(box[0]), px(box[1]), px(box[2]), px(box[3])),
        radius=px(radius),
        fill=fill,
        outline=outline,
        width=max(1, px(width)),
    )


def _fallback(
    draw: ImageDraw.ImageDraw, name: str, x: float, y: float, size: float, color: str
) -> None:
    if name == "favorite":
        _favorite(draw, x, y, size, color)
    elif name == "queue_music":
        _queue_music(draw, x, y, size, color)
    elif name == "download":
        _download(draw, x, y, size, color)
    elif name == "calendar_today":
        _calendar(draw, x, y, size, color)
    elif name == "schedule":
        _clock(draw, x, y, size, color)
    elif name == "explicit":
        _explicit(draw, x, y, size, color)
    elif name == "album":
        _album(draw, x, y, size, color)
    elif name == "music_note":
        _music_note(draw, x, y, size, color)
    elif name == "graphic_eq":
        _quality(draw, x, y, size, color)


def _favorite(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, color: str) -> None:
    radius = size * 0.26
    draw.ellipse(
        (
            px(x + size * 0.04),
            px(y + size * 0.10),
            px(x + size * 0.04 + 2 * radius),
            px(y + size * 0.10 + 2 * radius),
        ),
        fill=color,
    )
    draw.ellipse(
        (
            px(x + size * 0.48),
            px(y + size * 0.10),
            px(x + size * 0.48 + 2 * radius),
            px(y + size * 0.10 + 2 * radius),
        ),
        fill=color,
    )
    draw.polygon(
        [
            (px(x + size * 0.04), px(y + size * 0.36)),
            (px(x + size * 0.50), px(y + size * 0.92)),
            (px(x + size * 0.96), px(y + size * 0.36)),
        ],
        fill=color,
    )


def _queue_music(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, color: str) -> None:
    width = max(1, px(size * 0.06))
    for index, length in enumerate((0.55, 0.42, 0.30)):
        line_y = y + size * (0.22 + index * 0.18)
        draw.line(
            (px(x + size * 0.06), px(line_y), px(x + size * 0.06 + size * length), px(line_y)),
            fill=color,
            width=width,
        )
    draw.ellipse(
        (px(x + size * 0.50), px(y + size * 0.58), px(x + size * 0.76), px(y + size * 0.84)),
        fill=color,
    )
    draw.line(
        (px(x + size * 0.74), px(y + size * 0.71), px(x + size * 0.74), px(y + size * 0.18)),
        fill=color,
        width=width,
    )
    draw.line(
        (px(x + size * 0.74), px(y + size * 0.18), px(x + size * 0.94), px(y + size * 0.28)),
        fill=color,
        width=width,
    )


def _download(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, color: str) -> None:
    width = max(1, px(size * 0.07))
    draw.line(
        (px(x + size * 0.50), px(y + size * 0.10), px(x + size * 0.50), px(y + size * 0.62)),
        fill=color,
        width=width,
    )
    draw.line(
        (
            px(x + size * 0.28),
            px(y + size * 0.44),
            px(x + size * 0.50),
            px(y + size * 0.66),
            px(x + size * 0.72),
            px(y + size * 0.44),
        ),
        fill=color,
        width=width,
        joint="curve",
    )
    draw.line(
        (px(x + size * 0.16), px(y + size * 0.82), px(x + size * 0.84), px(y + size * 0.82)),
        fill=color,
        width=width,
    )
    draw.line(
        (px(x + size * 0.16), px(y + size * 0.82), px(x + size * 0.16), px(y + size * 0.66)),
        fill=color,
        width=width,
    )
    draw.line(
        (px(x + size * 0.84), px(y + size * 0.82), px(x + size * 0.84), px(y + size * 0.66)),
        fill=color,
        width=width,
    )


def _calendar(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, color: str) -> None:
    _rounded_rect(draw, (x + 2, y + 5, x + size - 2, y + size - 2), 3, outline=color)
    draw.line(
        (px(x + 2), px(y + size * 0.38), px(x + size - 2), px(y + size * 0.38)),
        fill=color,
        width=max(1, px(1.6)),
    )
    for offset in (x + size * 0.27, x + size * 0.73):
        draw.line(
            (px(offset), px(y + 2), px(offset), px(y + size * 0.26)),
            fill=color,
            width=max(1, px(1.6)),
        )
    for column in (0.27, 0.50, 0.73):
        for row in (0.58, 0.78):
            draw.ellipse(
                (
                    px(x + size * column - 1.5),
                    px(y + size * row - 1.5),
                    px(x + size * column + 1.5),
                    px(y + size * row + 1.5),
                ),
                fill=color,
            )


def _clock(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, color: str) -> None:
    draw.ellipse(
        (px(x + 2), px(y + 2), px(x + size - 2), px(y + size - 2)),
        outline=color,
        width=max(1, px(1.6)),
    )
    draw.line(
        (px(x + size / 2), px(y + size / 2), px(x + size / 2), px(y + size * 0.24)),
        fill=color,
        width=max(1, px(1.6)),
    )
    draw.line(
        (
            px(x + size / 2),
            px(y + size / 2),
            px(x + size * 0.76),
            px(y + size * 0.58),
        ),
        fill=color,
        width=max(1, px(1.6)),
    )


def _explicit(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, color: str) -> None:
    _rounded_rect(draw, (x + 2, y + 2, x + size - 2, y + size - 2), 3, fill=color)
    try:
        font = load_font(px(size * 0.62), "bold")
    except OSError:
        return
    draw.text(
        (px(x + size / 2), px(y + size / 2)),
        "E",
        font=font,
        fill="#FFFFFF",
        anchor="mm",
    )


def _album(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, color: str) -> None:
    _rounded_rect(draw, (x + 2, y + 2, x + size - 2, y + size - 2), 3, outline=color)
    draw.ellipse(
        (px(x + size * 0.30), px(y + size * 0.30), px(x + size * 0.70), px(y + size * 0.70)),
        outline=color,
        width=max(1, px(1.4)),
    )
    draw.ellipse(
        (px(x + size * 0.46), px(y + size * 0.46), px(x + size * 0.54), px(y + size * 0.54)),
        fill=color,
    )


def _music_note(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, color: str) -> None:
    width = max(1, px(size * 0.07))
    draw.ellipse(
        (px(x + 2), px(y + size * 0.62), px(x + size * 0.42), px(y + size * 0.94)),
        fill=color,
    )
    draw.line(
        (px(x + size * 0.38), px(y + size * 0.78), px(x + size * 0.38), px(y + 3)),
        fill=color,
        width=width,
    )
    draw.line(
        (px(x + size * 0.38), px(y + 3), px(x + size * 0.92), px(y + size * 0.16)),
        fill=color,
        width=width,
    )


def _quality(draw: ImageDraw.ImageDraw, x: float, y: float, size: float, color: str) -> None:
    heights = (0.34, 0.58, 0.82, 0.46)
    bar_width = size * 0.14
    gap = size * 0.10
    for index, height in enumerate(heights):
        left = x + 2 + index * (bar_width + gap)
        top = y + size - 2 - size * height
        _rounded_rect(
            draw,
            (left, top, left + bar_width, y + size - 2),
            bar_width / 2,
            fill=color,
        )


def draw_icon(
    draw: ImageDraw.ImageDraw,
    name: str,
    x: float,
    y: float,
    size: float,
    color: str,
) -> None:
    """Draw a Material Symbols icon, or a vector fallback, at logical coordinates."""
    glyph = _material_glyph(name, px(size))
    if glyph is not None:
        font, codepoint = glyph
        draw.text(
            (px(x + size / 2), px(y + size / 2)),
            chr(codepoint),
            font=font,
            fill=color,
            anchor="mm",
        )
        return
    _fallback(draw, name, x, y, size, color)
