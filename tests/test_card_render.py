"""Rendering, dry-run and cover-cache tests for the card renderer."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from mutagen.id3 import APIC, ID3
from PIL import Image

from spotify_bot.card import (
    CardData,
    extract_embedded_cover,
    fetch_cover,
    render_card,
    render_dry_run,
)
from spotify_bot.card.render import dry_run_fixtures

FONTS_DIR = Path(__file__).resolve().parents[1] / "FONTS"
FIXTURES = Path(__file__).parent / "fixtures"


def test_render_size_and_palette(tmp_path: Path, card_data: CardData) -> None:
    out = render_card(card_data, FONTS_DIR, tmp_path / "card.png")
    assert out.is_file()
    img = Image.open(out).convert("RGB")
    assert img.size == (1440, 1080)
    assert all(abs(a - b) <= 3 for a, b in zip(img.getpixel((10, 10)), (249, 249, 255)))
    assert all(abs(a - b) <= 3 for a, b in zip(img.getpixel((40, 40)), (255, 255, 255)))


def test_render_panel_and_mint_palette(tmp_path: Path, card_data: CardData) -> None:
    out = render_card(card_data, FONTS_DIR, tmp_path / "card.png")
    img = Image.open(out).convert("RGB")
    assert all(abs(a - b) <= 3 for a, b in zip(img.getpixel((100, 790)), (208, 248, 224)))


def test_render_dry_run_three_pngs(tmp_path: Path) -> None:
    paths = render_dry_run(FONTS_DIR, tmp_path / "preview")
    assert len(paths) == 3
    assert all(path.is_file() for path in paths)
    assert all(Image.open(path).size == (1440, 1080) for path in paths)
    assert len({path.name for path in paths}) == 3


def test_dry_run_has_normal_long_and_no_cover_variants() -> None:
    normal, long_title, no_cover = dry_run_fixtures()
    assert normal.title == "The Less I Know the Better"
    assert normal.explicit is True
    assert len(long_title.title) > len(normal.title)
    assert no_cover.cover_path is None
    assert no_cover.explicit is False


def test_render_sparse_data_does_not_crash(tmp_path: Path) -> None:
    data = CardData(title="", artist="")
    out = render_card(data, FONTS_DIR, tmp_path / "nested" / "sparse.png")
    assert out.is_file()
    assert Image.open(out).size == (1440, 1080)


@pytest.mark.asyncio
async def test_cover_cache(tmp_path: Path, respx_mock: object, track: object) -> None:
    route = respx_mock.get(track.cover_url).mock(return_value=httpx.Response(200, content=b"jpeg"))
    async with httpx.AsyncClient() as http:
        p1 = await fetch_cover(track, http, tmp_path)
        p2 = await fetch_cover(track, http, tmp_path)
    assert p1 == p2 == tmp_path / "sp-track-1.jpg"
    assert p1 is not None
    assert p1.read_bytes() == b"jpeg"
    assert route.call_count == 1


class _FailingHttp:
    async def get(self, *args: object, **kwargs: object) -> httpx.Response:
        raise AssertionError("network must not be used")


@pytest.mark.asyncio
async def test_cover_without_url_makes_no_request(tmp_path: Path) -> None:
    from spotify_bot.models import Track

    track = Track(spotify_id="no-cover", title="x", artist="y", cover_url=None)
    assert await fetch_cover(track, _FailingHttp(), tmp_path) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_cover_http_error_returns_none(
    tmp_path: Path, respx_mock: object, track: object
) -> None:
    respx_mock.get(track.cover_url).mock(return_value=httpx.Response(404))
    async with httpx.AsyncClient() as http:
        assert await fetch_cover(track, http, tmp_path) is None
    assert not (tmp_path / "sp-track-1.jpg").exists()


@pytest.mark.asyncio
async def test_cover_empty_response_returns_none(
    tmp_path: Path, respx_mock: object, track: object
) -> None:
    respx_mock.get(track.cover_url).mock(return_value=httpx.Response(200, content=b""))
    async with httpx.AsyncClient() as http:
        assert await fetch_cover(track, http, tmp_path) is None
    assert not (tmp_path / "sp-track-1.jpg").exists()


def test_extract_embedded_cover_from_mp3(tmp_path: Path) -> None:
    audio = tmp_path / "track.mp3"
    frame = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\x00" * 413
    audio.write_bytes(frame * 40)
    tags = ID3()
    tags.add(
        APIC(
            encoding=3,
            mime="image/png",
            type=3,
            desc="",
            data=(FIXTURES / "cover.png").read_bytes(),
        )
    )
    tags.save(audio)

    cover = extract_embedded_cover(audio, tmp_path / "cache", "local-file:1")

    assert cover is not None
    with Image.open(cover) as image:
        assert image.format == "PNG"
        assert image.width > 0


def test_extract_embedded_cover_without_artwork_returns_none(tmp_path: Path) -> None:
    audio = tmp_path / "track.mp3"
    frame = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\x00" * 413
    audio.write_bytes(frame * 40)
    ID3().save(audio)

    assert extract_embedded_cover(audio, tmp_path / "cache", "local-file:2") is None


def test_render_does_not_mutate_card_data(tmp_path: Path, card_data: CardData) -> None:
    untouched = replace(card_data)
    render_card(card_data, FONTS_DIR, tmp_path / "card.png")
    assert card_data == untouched


def test_render_japanese_title_and_artist(tmp_path: Path, card_data: CardData) -> None:
    localized = replace(
        card_data,
        title="ネココタマツリ",
        artist="COOL&CREATE",
        album="スーパーあまねりお (COOL&CREATE 東方ボーカルコレクションII)",
    )

    out = render_card(localized, FONTS_DIR, tmp_path / "card-jp.png")

    assert out.is_file()
    with Image.open(out) as image:
        assert image.size == (1440, 1080)


def test_render_dry_run_with_no_fixtures_returns_empty(tmp_path: Path) -> None:
    assert render_dry_run(FONTS_DIR, tmp_path, fixtures=[]) == []
