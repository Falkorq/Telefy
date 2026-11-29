"""Card layout, eight-chip labels and the 1440x1080 composition."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from .cover import load_cover, placeholder_cover
from .fonts import (
    ARTIST_SIZES,
    SCALE,
    fit_line,
    fit_title,
    load_font,
    px,
)
from .icons import draw_icon
from .palette import (
    BACKGROUND,
    BORDER,
    CHIP,
    MINT,
    PERIWINKLE,
    PRIMARY,
    SECONDARY,
    SURFACE,
    TITLE,
    rgba,
)

CARD_W = 1440
CARD_H = 1080
CARD_INSET = 24
CARD_RADIUS = 48

COVER_X = 80
COVER_Y = 104
COVER_SIZE = 520
COVER_RADIUS = 32
COVER_MATTE = 6

TEXT_X = 648
TEXT_MAX_W = 712
EYEBROW_Y = 100
TITLE_Y = 152
ARTIST_GAP = 22

CHIP_H = 54
CHIP_RADIUS = 27
CHIP_PAD = 18
CHIP_ICON = 26
CHIP_GAP = 8
CHIP_FONT_SIZE = 26
CHIP_ROW_GAP = 10
LEFT_CHIP_Y = 680

PANEL_X = 80
PANEL_Y = 780
PANEL_W = 1280
PANEL_H = 120
PANEL_RADIUS = 28

FOOTER_Y = 1000
FOOTER_LEFT = "yui.fm"
FOOTER_RIGHT = "@yunakiya"

ALBUM_TYPES = {
    "album": "Альбом",
    "single": "Сингл",
    "ep": "EP",
    "compilation": "Сборник",
    "compilation album": "Сборник",
    "live": "Live",
    "soundtrack": "Саундтрек",
}


@dataclass(frozen=True, kw_only=True)
class CardData:
    """Everything needed to draw one card."""

    title: str
    artist: str
    album: str | None = None
    year: int | None = None
    duration_s: int | None = None
    explicit: bool = False
    cover_path: Path | None = None
    source_icon: str = "favorite"
    source_name: str = "Избранное"
    track_position: int | None = None
    track_number: int | None = None
    total_tracks: int | None = None
    disc_number: int | None = None
    album_type: str | None = None
    quality_label: str | None = None


def format_duration(seconds: int | None) -> str | None:
    """Format seconds as ``m:ss`` (or ``h:mm:ss`` for very long tracks)."""
    if seconds is None or seconds < 0:
        return None
    total = int(seconds)
    if total >= 3600:
        return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"
    return f"{total // 60}:{total % 60:02d}"


def album_type_label(value: str | None) -> str | None:
    """Localise a Spotify ``album_type`` value for the chip."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    key = cleaned.lower().replace("-", " ").replace("_", " ")
    key = " ".join(key.split())
    if key in ALBUM_TYPES:
        return ALBUM_TYPES[key]
    return cleaned[:1].upper() + cleaned[1:]


def _track_chips(data: CardData) -> list[tuple[str, str]]:
    chips: list[tuple[str, str]] = []
    if data.year is not None and data.year > 0:
        chips.append(("calendar_today", str(data.year)))
    duration = format_duration(data.duration_s)
    if duration is not None:
        chips.append(("schedule", duration))
    if data.explicit:
        chips.append(("explicit", "explicit"))
    quality = (data.quality_label or "").strip()
    if quality:
        chips.append(("graphic_eq", quality))
    return chips


def _album_chip_rows(data: CardData) -> list[list[tuple[str, str]]]:
    first: list[tuple[str, str]] = []
    second: list[tuple[str, str]] = []
    album_type = album_type_label(data.album_type)
    if album_type is not None:
        first.append(("album", album_type))
    if data.track_number is not None and data.track_number > 0:
        first.append(("music_note", f"трек {data.track_number}"))
    if data.total_tracks is not None and data.total_tracks > 0:
        second.append(("queue_music", f"{data.total_tracks} треков"))
    if data.disc_number is not None and data.disc_number > 0:
        second.append(("album", f"диск {data.disc_number}"))
    return [row for row in (first, second) if row]


def chip_labels(data: CardData) -> list[tuple[str, str]]:
    """Return icon/label pairs in render order, omitting missing facts."""
    album = [chip for row in _album_chip_rows(data) for chip in row]
    return [*_track_chips(data), *album]


def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, size[0] - 1, size[1] - 1),
        radius=radius,
        fill=255,
    )
    return mask


def _blob(
    cx: float, cy: float, radius: float, points: int = 72, wobble: float = 0.06
) -> list[tuple[int, int]]:
    result: list[tuple[int, int]] = []
    for index in range(points):
        angle = 2 * math.pi * index / points
        current = radius * (1 + wobble * math.sin(5 * angle) + 0.025 * math.cos(9 * angle))
        result.append((px(cx + current * math.cos(angle)), px(cy + current * math.sin(angle))))
    return result


def _sparkle(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    radius: float,
    color: tuple[int, int, int, int],
) -> None:
    thin = max(1, px(1.2))
    hairline = max(1, px(1.0))
    draw.line((px(x - radius), px(y), px(x + radius), px(y)), fill=color, width=thin)
    draw.line((px(x), px(y - radius), px(x), px(y + radius)), fill=color, width=thin)
    diagonal = radius * 0.45
    draw.line(
        (px(x - diagonal), px(y - diagonal), px(x + diagonal), px(y + diagonal)),
        fill=color,
        width=hairline,
    )
    draw.line(
        (px(x - diagonal), px(y + diagonal), px(x + diagonal), px(y - diagonal)),
        fill=color,
        width=hairline,
    )


def _background() -> Image.Image:
    canvas = Image.new("RGBA", (px(CARD_W), px(CARD_H)), rgba(BACKGROUND, 255))
    tint = Image.new("RGBA", canvas.size, rgba(BACKGROUND, 0))
    draw = ImageDraw.Draw(tint)
    draw.ellipse(
        (px(1000), px(-220), px(1600), px(420)),
        fill=rgba(PERIWINKLE, 45),
    )
    draw.ellipse(
        (px(-320), px(700), px(360), px(1200)),
        fill=rgba(MINT, 34),
    )
    tint = tint.filter(ImageFilter.GaussianBlur(px(72)))
    return Image.alpha_composite(canvas, tint)


def _decor(canvas: Image.Image) -> Image.Image:
    layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    petals = (
        (1390, -20, 150, 150),
        (1320, 70, 105, 120),
        (1420, 90, 90, 110),
        (1370, 155, 70, 90),
        (1290, -20, 85, 100),
    )
    for cx, cy, radius, alpha in petals:
        draw.ellipse(
            (px(cx - radius), px(cy - radius), px(cx + radius), px(cy + radius)),
            fill=rgba(PERIWINKLE, alpha),
        )
    inner = ((1385, 40, 70, 105), (1345, 100, 45, 85), (1415, 120, 38, 80))
    for cx, cy, radius, alpha in inner:
        draw.ellipse(
            (px(cx - radius), px(cy - radius), px(cx + radius), px(cy + radius)),
            fill=rgba(SURFACE, alpha),
        )
    _sparkle(draw, 1290, 90, 12, rgba(SURFACE, 210))
    _sparkle(draw, 1405, 190, 8, rgba(SURFACE, 190))
    _sparkle(draw, 1250, 30, 7, rgba(SURFACE, 180))

    squiggle: list[tuple[int, int]] = []
    for x in range(-40, 421, 4):
        y = 1010 + 18 * math.sin((x + 40) / 54) + 7 * math.sin((x + 40) / 23)
        squiggle.append((px(x), px(y)))
    draw.line(squiggle, fill=rgba(MINT, 210), width=px(34), joint="curve")
    for point in (squiggle[0], squiggle[-1]):
        draw.ellipse(
            (point[0] - px(19), point[1] - px(19), point[0] + px(19), point[1] + px(19)),
            fill=rgba(MINT, 230),
        )

    halo = Image.new("RGBA", canvas.size, rgba(SURFACE, 0))
    ImageDraw.Draw(halo).polygon(_blob(340, 364, 300, wobble=0.05), fill=rgba(PERIWINKLE, 60))
    halo = halo.filter(ImageFilter.GaussianBlur(px(6)))
    layer = Image.alpha_composite(layer, halo)

    mask = _rounded_mask(canvas.size, px(CARD_RADIUS))
    layer.putalpha(ImageChops.multiply(layer.getchannel("A"), mask))
    return Image.alpha_composite(canvas, layer)


def _draw_cover(canvas: Image.Image, data: CardData) -> None:
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (
            px(COVER_X - COVER_MATTE),
            px(COVER_Y - COVER_MATTE),
            px(COVER_X + COVER_SIZE + COVER_MATTE),
            px(COVER_Y + COVER_SIZE + COVER_MATTE),
        ),
        radius=px(COVER_RADIUS + COVER_MATTE),
        fill=SURFACE,
        outline=BORDER,
        width=px(1),
    )
    size_px = px(COVER_SIZE)
    cover = load_cover(data.cover_path, size_px)
    if cover is None:
        cover = placeholder_cover(size_px)
    mask = _rounded_mask((size_px, size_px), px(COVER_RADIUS))
    canvas.paste(cover, (px(COVER_X), px(COVER_Y)), mask)


def _draw_text(draw: ImageDraw.ImageDraw, data: CardData) -> float:
    eyebrow_font = load_font(px(26), "medium")
    draw.text((px(TEXT_X), px(EYEBROW_Y)), "сейчас играет", font=eyebrow_font, fill=PRIMARY)

    title_font, title_lines, title_size = fit_title(draw, data.title, TEXT_MAX_W)
    line_height = title_size * 1.16
    for index, line in enumerate(title_lines):
        draw.text(
            (px(TEXT_X), px(TITLE_Y + index * line_height)),
            line,
            font=title_font,
            fill=TITLE,
        )

    artist_y = TITLE_Y + len(title_lines) * line_height + ARTIST_GAP
    parts = [part for part in (data.artist.strip(), (data.album or "").strip()) if part]
    artist_text = " · ".join(parts)
    artist_font, fitted_artist = fit_line(draw, artist_text, TEXT_MAX_W, ARTIST_SIZES)
    draw.text((px(TEXT_X), px(artist_y)), fitted_artist, font=artist_font, fill=SECONDARY)
    # ``artist_y`` is the top of the text box; the chip row follows the
    # visual bottom of the line plus the designed gap.
    return artist_y + artist_font.size + 48


def _chip_width(draw: ImageDraw.ImageDraw, label: str, font: ImageFont.FreeTypeFont) -> float:
    return CHIP_PAD * 2 + CHIP_ICON + CHIP_GAP + draw.textlength(label, font=font) / SCALE


def _draw_chip(
    draw: ImageDraw.ImageDraw,
    icon: str,
    label: str,
    x: float,
    y: float,
    width: float,
    font: ImageFont.FreeTypeFont,
) -> None:
    draw.rounded_rectangle(
        (px(x), px(y), px(x + width), px(y + CHIP_H)),
        radius=px(CHIP_RADIUS),
        fill=CHIP,
    )
    draw_icon(draw, icon, x + CHIP_PAD, y + (CHIP_H - CHIP_ICON) / 2, CHIP_ICON, PRIMARY)
    draw.text(
        (px(x + CHIP_PAD + CHIP_ICON + CHIP_GAP), px(y + CHIP_H / 2)),
        label,
        font=font,
        fill=TITLE,
        anchor="lm",
    )


def _draw_chip_row(
    draw: ImageDraw.ImageDraw,
    chips: list[tuple[str, str]],
    x: float,
    y: float,
    font: ImageFont.FreeTypeFont,
) -> None:
    cursor = x
    for icon, label in chips:
        width = _chip_width(draw, label, font)
        _draw_chip(draw, icon, label, cursor, y, width, font)
        cursor += width + CHIP_ROW_GAP


def _draw_chips(draw: ImageDraw.ImageDraw, data: CardData, right_y: float) -> None:
    font = load_font(px(CHIP_FONT_SIZE), "medium")
    _draw_chip_row(draw, _track_chips(data), COVER_X, LEFT_CHIP_Y, font)
    for index, row in enumerate(_album_chip_rows(data)):
        _draw_chip_row(draw, row, TEXT_X, right_y + index * (CHIP_H + CHIP_ROW_GAP), font)


def _draw_panel(draw: ImageDraw.ImageDraw, data: CardData) -> None:
    draw.rounded_rectangle(
        (px(PANEL_X), px(PANEL_Y), px(PANEL_X + PANEL_W), px(PANEL_Y + PANEL_H)),
        radius=px(PANEL_RADIUS),
        fill=MINT,
    )
    icon = data.source_icon.strip() or "favorite"
    draw_icon(draw, icon, PANEL_X + 30, PANEL_Y + 40, 40, PRIMARY)

    source_name = data.source_name.strip()
    if source_name:
        source_font, fitted = fit_line(
            draw,
            source_name,
            840,
            [34, 30],
            weight="semibold",
        )
        draw.text(
            (px(PANEL_X + 98), px(PANEL_Y + PANEL_H / 2)),
            fitted,
            font=source_font,
            fill=TITLE,
            anchor="lm",
        )

    if data.track_position is not None:
        number_font = load_font(px(30), "medium")
        draw.text(
            (px(PANEL_X + PANEL_W - 32), px(PANEL_Y + PANEL_H / 2)),
            f"трек №{data.track_position}",
            font=number_font,
            fill=PRIMARY,
            anchor="rm",
        )


def _draw_footer(draw: ImageDraw.ImageDraw) -> None:
    footer_font = load_font(px(28), "medium")
    draw.text((px(80), px(FOOTER_Y)), FOOTER_LEFT, font=footer_font, fill=SECONDARY)
    handle_font = load_font(px(24), "medium")
    draw.text(
        (px(1360), px(FOOTER_Y)),
        FOOTER_RIGHT,
        font=handle_font,
        fill=SECONDARY,
        anchor="ra",
    )
    _sparkle(draw, 1350, 960, 9, rgba(PERIWINKLE, 230))
    _sparkle(draw, 1310, 910, 5, rgba(PERIWINKLE, 180))


def render_card_image(data: CardData) -> Image.Image:
    """Render ``data`` to a 1440x1080 RGB image.

    Font loading uses the directory configured by
    :func:`spotify_bot.card.fonts.use_fonts_dir` (``render_card`` sets it).
    """
    canvas = _background()
    ImageDraw.Draw(canvas).rounded_rectangle(
        (
            px(CARD_INSET),
            px(CARD_INSET),
            px(CARD_W - CARD_INSET),
            px(CARD_H - CARD_INSET),
        ),
        radius=px(CARD_RADIUS),
        fill=SURFACE,
    )
    canvas = _decor(canvas)
    ImageDraw.Draw(canvas).rounded_rectangle(
        (
            px(CARD_INSET),
            px(CARD_INSET),
            px(CARD_W - CARD_INSET),
            px(CARD_H - CARD_INSET),
        ),
        radius=px(CARD_RADIUS),
        outline=BORDER,
        width=px(1),
    )
    _draw_cover(canvas, data)

    draw = ImageDraw.Draw(canvas)
    right_y = _draw_text(draw, data)
    _draw_chips(draw, data, right_y)
    _draw_panel(draw, data)
    _draw_footer(draw)

    return canvas.convert("RGB").resize((CARD_W, CARD_H), Image.Resampling.LANCZOS)
