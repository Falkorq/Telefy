"""Playlist URL/URI parsing used by the owner panel."""

from __future__ import annotations

import pytest

from spotify_bot.spotify.client import parse_playlist_id

PLAYLIST_ID = "37i9dQZF1DXcBWIGoYBM5M"


@pytest.mark.parametrize(
    "text",
    [
        f"https://open.spotify.com/playlist/{PLAYLIST_ID}",
        f"http://open.spotify.com/playlist/{PLAYLIST_ID}",
        f"https://open.spotify.com/playlist/{PLAYLIST_ID}?si=abc123",
        f"https://open.spotify.com/intl-ru/playlist/{PLAYLIST_ID}?si=abc123",
        f"open.spotify.com/playlist/{PLAYLIST_ID}",
        f"  https://open.spotify.com/playlist/{PLAYLIST_ID}  ",
        f"spotify:playlist:{PLAYLIST_ID}",
        PLAYLIST_ID,
    ],
)
def test_parse_playlist_id_accepts_spotify_links(text: str) -> None:
    assert parse_playlist_id(text) == PLAYLIST_ID


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "not a link",
        "https://example.com/playlist/abc",
        "https://open.spotify.com/track/abc",
        "https://open.spotify.com/album/abc",
        "https://open.spotify.com/playlist/",
        "spotify:track:abc",
        "spotify:artist:abc",
        "abc",
    ],
)
def test_parse_playlist_id_rejects_other_text(text: str) -> None:
    assert parse_playlist_id(text) is None
