"""Font loading and text fitting for the card renderer.

Layout values are expressed in logical (1440x1080) pixels. The renderer draws
on a 2x canvas, so helpers here take logical sizes and scale them with
:data:`SCALE`. ``load_font`` itself takes an exact pixel size.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from PIL import ImageDraw, ImageFont

SCALE = 2

TITLE_SIZES = (64, 58, 52, 48, 44)
ARTIST_SIZES = (40, 36, 34, 32)
ELLIPSIS = "…"

FONT_FILES = {
    "regular": "Inter-Regular.ttf",
    "medium": "Inter-Medium.ttf",
    "semibold": "Inter-SemiBold.ttf",
    "bold": "Inter-Bold.ttf",
}

CJK_FONT_FILE = "NotoSansJP-VariableFont_wght.ttf"
_CJK_WEIGHTS = {
    "regular": "Regular",
    "medium": "Medium",
    "semibold": "SemiBold",
    "bold": "Bold",
}

# Inter covers Latin, Greek and Cyrillic but not CJK. Noto Sans JP covers
# Japanese, Chinese, Korean, Latin and Cyrillic, so one fallback font is
# enough for mixed Spotify titles.
_CJK_RANGES = (
    (0x2E80, 0x2FFF),   # CJK radicals, Kangxi
    (0x3000, 0x30FF),   # CJK punctuation, Hiragana, Katakana
    (0x3400, 0x4DBF),   # CJK Extension A
    (0x4E00, 0x9FFF),   # CJK Unified Ideographs
    (0xAC00, 0xD7AF),   # Hangul syllables
    (0xF900, 0xFAFF),   # CJK compatibility ideographs
    (0xFF00, 0xFFEF),   # Fullwidth forms
)

_WEIGHT_ALIASES = {
    "regular": "regular",
    "normal": "regular",
    "400": "regular",
    "medium": "medium",
    "500": "medium",
    "semibold": "semibold",
    "semi-bold": "semibold",
    "600": "semibold",
    "bold": "bold",
    "700": "bold",
}

_DEFAULT_FONTS_DIR = Path(__file__).resolve().parents[3] / "FONTS"
_fonts_dir_override: Path | None = None


def px(value: float) -> int:
    """Convert a logical coordinate or size to the 2x canvas."""
    return round(value * SCALE)


def get_fonts_dir() -> Path:
    """Return the directory holding the bundled TTF files."""
    if _fonts_dir_override is not None:
        return _fonts_dir_override
    env_value = os.environ.get("FONTS_DIR")
    if env_value:
        return Path(env_value)
    return _DEFAULT_FONTS_DIR


@contextmanager
def use_fonts_dir(fonts_dir: Path) -> Iterator[None]:
    """Temporarily point font loading at ``fonts_dir``."""
    global _fonts_dir_override
    previous = _fonts_dir_override
    _fonts_dir_override = Path(fonts_dir)
    try:
        yield
    finally:
        _fonts_dir_override = previous


@lru_cache(maxsize=128)
def _cached_font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


@lru_cache(maxsize=64)
def _cached_cjk_font(path: str, size: int, weight: str) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(path, size)
    try:
        font.set_variation_by_name(_CJK_WEIGHTS[weight])
    except (OSError, ValueError):
        # Static builds and older FreeType do not expose named variations.
        pass
    return font


def has_cjk(text: str) -> bool:
    """Return True when ``text`` needs the CJK fallback font."""
    return any(
        any(start <= ord(char) <= end for start, end in _CJK_RANGES)
        for char in text
    )


def load_font(size: int, weight: str = "regular") -> ImageFont.FreeTypeFont:
    """Load an Inter font at an exact pixel size.

    ``weight`` accepts ``regular``/``medium``/``semibold``/``bold`` as well as
    the numeric aliases 400/500/600/700. Sizes are canvas pixels; callers that
    work in logical pixels should pass ``px(size)``.
    """
    if size <= 0:
        raise ValueError(f"font size must be positive, got {size}")
    normalized = _WEIGHT_ALIASES.get(weight.strip().lower())
    if normalized is None:
        choices = ", ".join(sorted(FONT_FILES))
        raise ValueError(f"unknown font weight {weight!r}; choose one of {choices}")
    path = get_fonts_dir() / FONT_FILES[normalized]
    if not path.is_file():
        raise FileNotFoundError(
            f"font file not found: {path}; run scripts/vendor_material_symbols.py"
        )
    return _cached_font(str(path), size)


def load_font_for_text(
    text: str, size: int, weight: str = "regular"
) -> ImageFont.FreeTypeFont:
    """Load Inter, or Noto Sans JP when the string contains CJK characters."""
    if not has_cjk(text):
        return load_font(size, weight)
    if size <= 0:
        raise ValueError(f"font size must be positive, got {size}")
    normalized = _WEIGHT_ALIASES.get(weight.strip().lower())
    if normalized is None:
        choices = ", ".join(sorted(FONT_FILES))
        raise ValueError(f"unknown font weight {weight!r}; choose one of {choices}")
    path = get_fonts_dir() / CJK_FONT_FILE
    if not path.is_file():
        raise FileNotFoundError(
            f"CJK fallback font not found: {path}; see FONTS/NotoSansJP-OFL.txt"
        )
    return _cached_cjk_font(str(path), size, normalized)


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width_px: int,
) -> list[str]:
    """Wrap text into lines, splitting unbroken words that are too wide."""
    words = text.split()
    if not words:
        return [""]

    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if draw.textlength(candidate, font=font) <= max_width_px:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        if draw.textlength(word, font=font) <= max_width_px:
            current = word
            continue
        chunk = ""
        for char in word:
            if draw.textlength(chunk + char, font=font) <= max_width_px:
                chunk += char
            else:
                if chunk:
                    lines.append(chunk)
                chunk = char
        current = chunk
    if current:
        lines.append(current)
    return lines or [""]


def _ellipsize(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width_px: int,
    *,
    force: bool = False,
) -> str:
    if not text:
        return ELLIPSIS if force else text
    if not force and draw.textlength(text, font=font) <= max_width_px:
        return text
    trimmed = text
    while trimmed and draw.textlength(trimmed + ELLIPSIS, font=font) > max_width_px:
        trimmed = trimmed[:-1]
    return trimmed.rstrip() + ELLIPSIS


def fit_title(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: float,
    max_lines: int = 2,
) -> tuple[ImageFont.FreeTypeFont, list[str], int]:
    """Fit a title in at most ``max_lines`` lines, shrinking from 64 to 44 px.

    Returns the 2x font, the wrapped lines and the logical font size. When the
    title cannot fit even at 44 px, the last line is ellipsized.
    """
    if max_lines < 1:
        raise ValueError("max_lines must be at least 1")
    max_width_px = px(max_width)
    for size in TITLE_SIZES:
        font = load_font_for_text(text, px(size), "bold")
        lines = _wrap_text(draw, text, font, max_width_px)
        if len(lines) <= max_lines and all(
            draw.textlength(line, font=font) <= max_width_px for line in lines
        ):
            return font, lines, size

    size = TITLE_SIZES[-1]
    font = load_font_for_text(text, px(size), "bold")
    lines = _wrap_text(draw, text, font, max_width_px)
    truncated = len(lines) > max_lines
    if truncated:
        lines = lines[:max_lines]
    if not lines:
        lines = [""]
    lines[-1] = _ellipsize(draw, lines[-1], font, max_width_px, force=truncated)
    return font, lines, size


def fit_line(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: float,
    sizes: tuple[int, ...] | list[int],
    weight: str = "regular",
) -> tuple[ImageFont.FreeTypeFont, str]:
    """Fit one line by trying ``sizes`` in order, then ellipsizing."""
    if not sizes:
        raise ValueError("sizes must not be empty")
    max_width_px = px(max_width)
    for size in sizes:
        font = load_font_for_text(text, px(size), weight)
        if draw.textlength(text, font=font) <= max_width_px:
            return font, text
    font = load_font_for_text(text, px(sizes[-1]), weight)
    return font, _ellipsize(draw, text, font, max_width_px)
