"""Odesli platform links, caption formatting and public post links."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace

import httpx
import pytest

from spotify_bot.models import Track
from spotify_bot.telegram.links import (
    CAPTION_MARKER,
    ODESLI_URL,
    PlatformLinks,
    build_caption,
    fetch_platform_links,
    format_post_link,
)

SPOTIFY_URL = "https://open.spotify.com/track/x"
APPLE_URL = "https://music.apple.com/x"
YOUTUBE_URL = "https://music.youtube.com/x"

FULL_ODESLI_PAYLOAD = {
    "linksByPlatform": {
        "spotify": {"url": SPOTIFY_URL},
        "appleMusic": {"url": APPLE_URL},
        "youtubeMusic": {"url": YOUTUBE_URL},
        "tidal": {"url": "https://tidal.com/x"},
        "qobuz": {"url": "https://qobuz.com/x"},
        "deezer": {"url": "https://deezer.com/x"},
    }
}


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.mark.asyncio
async def test_odesli_links(http: httpx.AsyncClient, respx_mock) -> None:
    route = respx_mock.get(ODESLI_URL).mock(
        return_value=httpx.Response(200, json=FULL_ODESLI_PAYLOAD)
    )

    links = await fetch_platform_links(SPOTIFY_URL, http)

    assert links.spotify == SPOTIFY_URL
    assert links.apple_music == APPLE_URL
    assert links.youtube_music == YOUTUBE_URL
    assert links.tidal == "https://tidal.com/x"
    assert links.qobuz == "https://qobuz.com/x"
    assert links.deezer == "https://deezer.com/x"
    assert route.calls[0].request.url.params["url"] == SPOTIFY_URL


@pytest.mark.asyncio
async def test_odesli_keeps_spotify_input_when_payload_lacks_it(
    http: httpx.AsyncClient, respx_mock
) -> None:
    respx_mock.get(ODESLI_URL).mock(
        return_value=httpx.Response(
            200, json={"linksByPlatform": {"appleMusic": {"url": APPLE_URL}}}
        )
    )

    links = await fetch_platform_links(SPOTIFY_URL, http)

    assert links.spotify == SPOTIFY_URL
    assert links.apple_music == APPLE_URL
    assert links.youtube_music is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("connection refused"),
        httpx.ReadTimeout("timed out"),
        httpx.ConnectTimeout("connect timed out"),
        RuntimeError("client crashed"),
    ],
)
async def test_odesli_network_error_falls_back_to_spotify(
    http: httpx.AsyncClient, respx_mock, error: Exception
) -> None:
    respx_mock.get(ODESLI_URL).mock(side_effect=error)

    links = await fetch_platform_links(SPOTIFY_URL, http)

    assert links == PlatformLinks(SPOTIFY_URL, None, None)


@pytest.mark.asyncio
async def test_odesli_http_error_falls_back_to_spotify(
    http: httpx.AsyncClient, respx_mock
) -> None:
    respx_mock.get(ODESLI_URL).mock(return_value=httpx.Response(503))

    links = await fetch_platform_links(SPOTIFY_URL, http)

    assert links == PlatformLinks(SPOTIFY_URL, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [b"not json", b"[]", b'{"linksByPlatform": []}'],
)
async def test_odesli_malformed_response_falls_back_to_spotify(
    http: httpx.AsyncClient, respx_mock, body: bytes
) -> None:
    respx_mock.get(ODESLI_URL).mock(return_value=httpx.Response(200, content=body))

    links = await fetch_platform_links(SPOTIFY_URL, http)

    assert links == PlatformLinks(SPOTIFY_URL, None, None)


@pytest.mark.asyncio
async def test_odesli_ignores_non_url_values(
    http: httpx.AsyncClient, respx_mock
) -> None:
    respx_mock.get(ODESLI_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "linksByPlatform": {
                    "appleMusic": {"url": "not a url"},
                    "youtubeMusic": {"url": None},
                    "tidal": "https://tidal.com/x",
                }
            },
        )
    )

    links = await fetch_platform_links(SPOTIFY_URL, http)

    assert links.apple_music is None
    assert links.youtube_music is None
    assert links.tidal is None
    assert links.spotify == SPOTIFY_URL


def test_caption_exact_format(track: Track) -> None:
    links = PlatformLinks(SPOTIFY_URL, APPLE_URL, YOUTUBE_URL)

    text = build_caption(track, links)

    assert text == (
        "The Less I Know the Better — Tame Impala\n"
        "Currents · 2015 · 3:36\n"
        "\n"
        f'<a href="{SPOTIFY_URL}">Spotify</a> · '
        f'<a href="{APPLE_URL}">Apple Music</a> · '
        f'<a href="{YOUTUBE_URL}">YouTube Music</a>'
        f"{CAPTION_MARKER}"
    )
    assert text.endswith(CAPTION_MARKER)


def test_caption_omits_missing_platforms(track: Track) -> None:
    text = build_caption(track, PlatformLinks(SPOTIFY_URL, None, None))

    assert "Spotify" in text
    assert "Apple Music" not in text
    assert "YouTube Music" not in text
    assert text.count("<a href=") == 1


def test_caption_without_spotify_has_no_links(track: Track) -> None:
    text = build_caption(
        replace(track, spotify_url=None),
        PlatformLinks(None, None, None),
        has_spotify=False,
    )

    assert text == (
        "The Less I Know the Better — Tame Impala\n"
        "Currents · 2015 · 3:36\n"
        "\n"
        "без Spotify"
        f"{CAPTION_MARKER}"
    )
    assert "<a " not in text
    assert "Spotify</a>" not in text


def test_caption_escapes_html(track: Track) -> None:
    special = replace(
        track,
        title='<b>Song</b> & "quoted"',
        artist="A & B",
        album="<Album>",
    )

    text = build_caption(special, PlatformLinks(SPOTIFY_URL, None, None))

    assert text.startswith('&lt;b&gt;Song&lt;/b&gt; &amp; &quot;quoted&quot; — A &amp; B\n')
    assert "&lt;Album&gt;" in text
    assert "<b>Song</b>" not in text


def test_caption_metadata_line_uses_available_parts(track: Track) -> None:
    sparse = replace(track, album=None, duration_ms=None)

    text = build_caption(sparse, PlatformLinks(SPOTIFY_URL, None, None))

    assert text.splitlines()[1] == "2015"


def test_caption_omits_empty_metadata_line(track: Track) -> None:
    sparse = replace(track, album=None, year=None, duration_ms=None)

    text = build_caption(sparse, PlatformLinks(SPOTIFY_URL, None, None))

    assert text.splitlines()[1] == ""
    assert text.splitlines()[2].startswith('<a href="')


@pytest.mark.parametrize(
    ("duration_ms", "expected"),
    [(65_000, "1:05"), (0, "0:00"), (3_599_000, "59:59"), (216_000, "3:36")],
)
def test_caption_duration_format(
    track: Track, duration_ms: int, expected: str
) -> None:
    text = build_caption(
        replace(track, duration_ms=duration_ms), PlatformLinks(SPOTIFY_URL, None, None)
    )

    assert expected in text.splitlines()[1]


def test_format_post_link_public_channel() -> None:
    assert format_post_link(-1001234567890, "my_channel", 42) == (
        "https://t.me/my_channel/42"
    )


def test_format_post_link_public_channel_strips_at_sign() -> None:
    assert format_post_link(-1001234567890, "@my_channel", 42) == (
        "https://t.me/my_channel/42"
    )


def test_format_post_link_private_channel() -> None:
    assert format_post_link(-1001234567890, None, 42) == (
        "https://t.me/c/1234567890/42"
    )


def test_format_post_link_private_non_supergroup_chat() -> None:
    assert format_post_link(-200, "", 7) == "https://t.me/c/200/7"
