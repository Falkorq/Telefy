"""Public entry points for rendering the card PNG."""

from __future__ import annotations

import math
import os
import tempfile
import threading
from pathlib import Path

from PIL import Image, ImageDraw

from .fonts import px, use_fonts_dir
from .layout import CardData, render_card_image
from .palette import MINT, PERIWINKLE, SURFACE, TITLE

_RENDER_LOCK = threading.Lock()

_DRY_RUN_NAMES = (
    "card-01-normal.png",
    "card-02-long-title.png",
    "card-03-no-cover.png",
)


def render_card(data: CardData, fonts_dir: Path, out: Path) -> Path:
    """Render one card to ``out`` and return the written path."""
    out = Path(out)
    fonts_dir = Path(fonts_dir)
    out.parent.mkdir(parents=True, exist_ok=True)

    # Font loading uses module-level state; serialize renders so two cards
    # cannot observe each other's font directory.
    with _RENDER_LOCK, use_fonts_dir(fonts_dir):
        image = render_card_image(data)

    temp = out.with_name(f".{out.name}.tmp")
    try:
        image.save(temp, format="PNG", optimize=True)
        os.replace(temp, out)
    finally:
        temp.unlink(missing_ok=True)
    return out


def dry_run_fixtures(cover_path: Path | None = None) -> list[CardData]:
    """The three cards used by ``render --dry-run`` without arguments."""
    return [
        CardData(
            title="The Less I Know the Better",
            artist="Tame Impala",
            album="Currents",
            year=2015,
            duration_s=216,
            explicit=True,
            cover_path=cover_path,
            source_icon="favorite",
            source_name="Избранное",
            track_position=42,
            track_number=7,
            total_tracks=13,
            disc_number=1,
            album_type="album",
            quality_label="AAC 320",
        ),
        CardData(
            title=(
                "The Less I Know the Better (Sped Up Version) "
                "[feat. Someone With a Really Long Name]"
            ),
            artist="Tame Impala",
            album="Currents (Deluxe Edition)",
            year=2015,
            duration_s=216,
            explicit=False,
            cover_path=cover_path,
            source_icon="queue_music",
            source_name="Долгие поездки",
            track_position=43,
            track_number=8,
            total_tracks=13,
            disc_number=1,
            album_type="album",
            quality_label="MP3 320",
        ),
        CardData(
            title="Eventually",
            artist="Tame Impala",
            album="Currents",
            year=2015,
            duration_s=337,
            explicit=False,
            cover_path=None,
            source_icon="download",
            source_name="Из канала",
            track_position=7,
            track_number=9,
            total_tracks=13,
            disc_number=1,
            album_type="album",
            quality_label=None,
        ),
    ]


def _dry_run_cover(out_dir: Path) -> Path:
    """Draw a small generated cover so the normal dry-run card is not blank."""
    path = out_dir / "_dry-run-cover.jpg"
    if path.is_file():
        return path
    size = px(520)
    image = Image.new("RGB", (size, size), PERIWINKLE)
    draw = ImageDraw.Draw(image)
    draw.ellipse((px(48), px(28), px(440), px(420)), fill=SURFACE)
    draw.ellipse((px(298), px(250), px(570), px(522)), fill=MINT)
    wave: list[tuple[int, int]] = []
    for step in range(0, 521, 2):
        y = 300 + 48 * math.sin(step / 55) + 15 * math.sin(step / 19)
        wave.append((px(step), px(y)))
    draw.line(wave, fill=TITLE, width=px(14), joint="curve")
    draw.line((px(382), px(94), px(430), px(94)), fill=SURFACE, width=px(5))
    draw.line((px(406), px(70), px(406), px(118)), fill=SURFACE, width=px(5))
    image.save(path, format="JPEG", quality=92)
    return path


def _render_items(
    items: list[CardData],
    fonts_dir: Path,
    out_dir: Path,
    default_names: bool,
) -> list[Path]:
    paths: list[Path] = []
    for index, data in enumerate(items):
        if default_names and index < len(_DRY_RUN_NAMES):
            name = _DRY_RUN_NAMES[index]
        else:
            name = f"card-{index + 1:02d}.png"
        paths.append(render_card(data, fonts_dir, out_dir / name))
    return paths


def render_dry_run(
    fonts_dir: Path,
    out_dir: Path,
    fixtures: list[CardData] | None = None,
) -> list[Path]:
    """Render the default three preview cards, or the supplied fixtures."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if fixtures is not None:
        return _render_items(list(fixtures), fonts_dir, out_dir, False)

    with tempfile.TemporaryDirectory(prefix="spotify-card-dry-run-") as temp_dir:
        items = dry_run_fixtures(cover_path=_dry_run_cover(Path(temp_dir)))
        return _render_items(items, fonts_dir, out_dir, True)
