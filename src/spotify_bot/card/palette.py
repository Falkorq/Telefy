"""Card palette from the design spec (section 9.2)."""

from __future__ import annotations

BACKGROUND = "#F9F9FF"
SURFACE = "#FFFFFF"
TONAL = "#F0F3FF"
CHIP = "#EDF1FB"
PRIMARY = "#2060A4"
TITLE = "#183355"
MINT = "#D0F8E0"
PERIWINKLE = "#C9DEFF"
SECONDARY = "#6B7A91"
BORDER = "#B6C8E5"


def rgb(color: str) -> tuple[int, int, int]:
    """Convert ``#RRGGBB`` to an RGB tuple."""
    value = color.lstrip("#")
    if len(value) != 6:
        raise ValueError(f"expected #RRGGBB, got {color!r}")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def rgba(color: str, alpha: int) -> tuple[int, int, int, int]:
    """Convert ``#RRGGBB`` and an alpha value to an RGBA tuple."""
    red, green, blue = rgb(color)
    return (red, green, blue, max(0, min(255, alpha)))
