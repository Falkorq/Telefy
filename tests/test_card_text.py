"""Text, fitting and chip-label tests for the card renderer."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from spotify_bot.card import CardData, chip_labels, icons
from spotify_bot.card.fonts import (
    fit_line,
    fit_title,
    has_cjk,
    load_font,
    load_font_for_text,
)
from spotify_bot.card.layout import format_duration
from spotify_bot.card.palette import PRIMARY

FONTS_DIR = Path(__file__).resolve().parents[1] / "FONTS"


def _draw() -> ImageDraw.ImageDraw:
    return ImageDraw.Draw(Image.new("RGB", (10, 10)))


def test_fit_title_two_lines() -> None:
    draw = _draw()
    font, lines, size = fit_title(draw, "The Less I Know the Better", 712)
    assert len(lines) <= 2
    assert 44 <= size <= 64
    assert " ".join(lines) == "The Less I Know the Better"
    assert all(draw.textlength(line, font=font) <= 712 * 2 for line in lines)


def test_fit_title_short_title_stays_on_one_line() -> None:
    draw = _draw()
    font, lines, size = fit_title(draw, "Currents", 712)
    assert lines == ["Currents"]
    assert size == 64
    assert draw.textlength(lines[0], font=font) <= 712 * 2


def test_fit_title_ellipsizes_a_very_long_unbroken_title() -> None:
    draw = _draw()
    font, lines, size = fit_title(draw, "x" * 500, 712)
    assert size == 44
    assert len(lines) <= 2
    assert lines[-1].endswith("…")
    assert all(draw.textlength(line, font=font) <= 712 * 2 for line in lines)


def test_fit_title_honours_max_lines() -> None:
    draw = _draw()
    font, lines, size = fit_title(draw, "The Less I Know the Better", 712, max_lines=1)
    assert len(lines) == 1
    assert size < 64
    assert draw.textlength(lines[0], font=font) <= 712 * 2


def test_fit_line_shrinks_then_ellipsizes() -> None:
    draw = _draw()
    text = "Tame Impala · Currents (Collector's Edition Deluxe Remastered 2011)"
    font, fitted = fit_line(draw, text, 712, [40, 36, 34, 32])
    assert len(fitted) < len(text)
    assert fitted.endswith("…")
    assert draw.textlength(fitted, font=font) <= 712 * 2


def test_load_font_returns_requested_pixel_size() -> None:
    regular = load_font(40, "regular")
    bold = load_font(40, "bold")
    assert regular.size == 40
    assert bold.size == 40
    assert regular.getname()[0] == "Inter"
    assert bold.getname()[0] == "Inter"


def test_load_font_rejects_unknown_weight() -> None:
    with pytest.raises(ValueError, match="weight"):
        load_font(40, "ultra-heavy")


def test_cjk_text_uses_noto_sans_jp_fallback() -> None:
    assert has_cjk("ネココタマツリ")
    assert has_cjk("スーパーあまねりお")
    assert has_cjk("你好")
    assert has_cjk("안녕")
    assert not has_cjk("Tame Impala — Currents")
    font = load_font_for_text("ネココタマツリ", 40, "bold")
    assert font.getname()[0] == "Noto Sans JP"
    assert font.getname()[1] == "Bold"
    assert font.getlength("ネココタマツリ") > 0


def test_bundled_fonts_and_codepoints_are_present() -> None:
    for name in (
        "Inter-Regular.ttf",
        "Inter-Medium.ttf",
        "Inter-SemiBold.ttf",
        "Inter-Bold.ttf",
        "MaterialSymbolsRounded.ttf",
        "NotoSansJP-VariableFont_wght.ttf",
    ):
        path = FONTS_DIR / name
        assert path.is_file(), name
        assert path.stat().st_size > 0
    codepoints = json.loads((FONTS_DIR / "material_symbols_codepoints.json").read_text("utf-8"))
    assert {
        "favorite",
        "queue_music",
        "download",
        "calendar_today",
        "schedule",
        "explicit",
        "album",
        "music_note",
        "graphic_eq",
    } <= set(codepoints)
    assert (FONTS_DIR / "LICENSES" / "Inter-OFL.txt").is_file()
    assert (FONTS_DIR / "LICENSES" / "MaterialSymbols-Apache-2.0.txt").is_file()
    assert (FONTS_DIR / "LICENSES" / "NotoSansJP-OFL.txt").is_file()


def test_draw_icon_uses_material_symbols() -> None:
    image = Image.new("RGB", (200, 200), "white")
    icons.draw_icon(ImageDraw.Draw(image), "favorite", 10, 10, 26, PRIMARY)
    assert image.getbbox() is not None


def test_draw_icon_falls_back_without_material_font(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(icons, "get_fonts_dir", lambda: tmp_path)
    image = Image.new("RGB", (200, 200), "white")
    icons.draw_icon(ImageDraw.Draw(image), "favorite", 10, 10, 26, PRIMARY)
    assert image.getbbox() is not None


def test_format_duration() -> None:
    assert format_duration(None) is None
    assert format_duration(216) == "3:36"
    assert format_duration(5) == "0:05"
    assert format_duration(3725) == "1:02:05"


def test_chip_labels_full_eight(card_data: CardData) -> None:
    labels = chip_labels(replace(card_data, explicit=True))
    assert len(labels) == 8
    assert labels == [
        ("calendar_today", "2015"),
        ("schedule", "3:36"),
        ("explicit", "explicit"),
        ("graphic_eq", "AAC 320"),
        ("album", "Альбом"),
        ("music_note", "трек 1"),
        ("queue_music", "13 треков"),
        ("album", "диск 1"),
    ]


def test_chip_omits_missing_data(card_data: CardData) -> None:
    sparse = replace(
        card_data,
        explicit=False,
        quality_label=None,
        album_type=None,
        track_number=None,
        total_tracks=None,
        disc_number=None,
    )
    labels = chip_labels(sparse)
    texts = [text for _, text in labels]
    assert texts == ["2015", "3:36"]
    assert "explicit" not in texts
    assert "AAC 320" not in texts


def test_chip_labels_all_optional_missing() -> None:
    assert chip_labels(CardData(title="Untitled", artist="Unknown")) == []


@pytest.mark.parametrize(
    ("album_type", "expected"),
    [
        ("album", "Альбом"),
        ("single", "Сингл"),
        ("compilation", "Сборник"),
        ("ep", "EP"),
        ("live", "Live"),
    ],
)
def test_album_type_is_localised(card_data: CardData, album_type: str, expected: str) -> None:
    labels = chip_labels(replace(card_data, album_type=album_type))
    assert ("album", expected) in labels


def test_blank_values_are_omitted(card_data: CardData) -> None:
    labels = chip_labels(
        replace(card_data, year=None, duration_s=None, quality_label="", album_type=" ")
    )
    assert labels == [
        ("music_note", "трек 1"),
        ("queue_music", "13 треков"),
        ("album", "диск 1"),
    ]
