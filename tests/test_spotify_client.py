"""Spotify Web API client tests."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

from spotify_bot.spotify import client as client_module
from spotify_bot.spotify.auth import TOKEN_URL, TOKENS_KEY, SpotifyAuth, SpotifyAuthError
from spotify_bot.spotify.client import PlaylistInfo, SpotifyClient, TrackSourceItem

API = "https://api.spotify.com/v1"


async def fake_token(*, force: bool = False) -> str:
    return "token"


def track_payload(
    track_id: str = "abc",
    *,
    title: str = "The Less I Know the Better",
    artist: str = "Tame Impala",
    isrc: str | None = "USQE91500001",
    duration_ms: int = 216_320,
) -> dict[str, Any]:
    return {
        "id": track_id,
        "name": title,
        "artists": [{"name": artist}],
        "album": {
            "name": "Currents",
            "release_date": "2015-07-17",
            "album_type": "album",
            "total_tracks": 13,
            "images": [
                {"url": "https://i.scdn.co/image/large"},
                {"url": "https://i.scdn.co/image/small"},
            ],
        },
        "duration_ms": duration_ms,
        "explicit": False,
        "external_ids": {"isrc": isrc} if isrc else {},
        "external_urls": {"spotify": f"https://open.spotify.com/track/{track_id}"},
        "track_number": 8,
        "disc_number": 1,
    }


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.mark.asyncio
async def test_get_track_maps_metadata(http, respx_mock):
    respx_mock.get(f"{API}/tracks/abc").mock(
        return_value=httpx.Response(200, json=track_payload())
    )
    client = SpotifyClient(http, fake_token)

    result = await client.get_track("abc")

    assert result.spotify_id == "abc"
    assert result.title == "The Less I Know the Better"
    assert result.artist == "Tame Impala"
    assert result.album == "Currents"
    assert result.year == 2015
    assert result.duration_ms == 216_320
    assert result.explicit is False
    assert result.isrc == "USQE91500001"
    assert result.cover_url == "https://i.scdn.co/image/large"
    assert result.spotify_url == "https://open.spotify.com/track/abc"
    assert result.track_number == 8
    assert result.disc_number == 1
    assert result.album_type == "album"
    assert result.total_tracks == 13


@pytest.mark.asyncio
async def test_get_track_sends_bearer_token(http, respx_mock):
    route = respx_mock.get(f"{API}/tracks/abc").mock(
        return_value=httpx.Response(200, json=track_payload())
    )
    client = SpotifyClient(http, fake_token)

    await client.get_track("abc")

    assert route.calls[0].request.headers["Authorization"] == "Bearer token"


@pytest.mark.asyncio
async def test_search_track_by_isrc(http, respx_mock):
    route = respx_mock.get(f"{API}/search").mock(
        return_value=httpx.Response(
            200, json={"tracks": {"items": [track_payload(isrc="usqe91500001")]}}
        )
    )
    client = SpotifyClient(http, fake_token)

    result = await client.search_track(
        "USQE91500001", "The Less I Know the Better", "Tame Impala"
    )

    assert result is not None
    assert result.spotify_id == "abc"
    params = route.calls[0].request.url.params
    assert params["q"] == "isrc:USQE91500001"
    assert params["type"] == "track"
    assert params["limit"] == "5"
    assert len(route.calls) == 1


@pytest.mark.asyncio
async def test_search_track_falls_back_to_title_and_artist(http, respx_mock):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["q"].startswith("isrc:"):
            return httpx.Response(200, json={"tracks": {"items": []}})
        return httpx.Response(200, json={"tracks": {"items": [track_payload("xyz")]}})

    route = respx_mock.get(f"{API}/search").mock(side_effect=handler)
    client = SpotifyClient(http, fake_token)

    result = await client.search_track(
        "USQE91500001", "The Less I Know the Better", "Tame Impala"
    )

    assert result is not None
    assert result.spotify_id == "xyz"
    queries = [call.request.url.params["q"] for call in route.calls]
    assert queries == [
        "isrc:USQE91500001",
        "track:The Less I Know the Better artist:Tame Impala",
    ]


@pytest.mark.asyncio
async def test_search_track_retries_with_cleaned_featured_title(http, respx_mock):
    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["q"]
        if query.startswith("isrc:") or "(Ft" in query:
            return httpx.Response(200, json={"tracks": {"items": []}})
        if query == "track:girl you loud artist:Tyga":
            return httpx.Response(
                200,
                json={
                    "tracks": {
                        "items": [
                            track_payload(
                                "girl",
                                title="Girl You Loud",
                                artist="Chris Brown, Tyga",
                                duration_ms=213_398,
                            )
                        ]
                    }
                },
            )
        return httpx.Response(200, json={"tracks": {"items": []}})

    route = respx_mock.get(f"{API}/search").mock(side_effect=handler)
    client = SpotifyClient(http, fake_token)

    result = await client.search_track(
        None,
        "Girl You Loud (Ft Chris Brown)",
        "Tyga",
        duration_ms=213_591,
    )

    assert result is not None
    assert result.spotify_id == "girl"
    queries = [call.request.url.params["q"] for call in route.calls]
    assert queries == [
        "track:Girl You Loud (Ft Chris Brown) artist:Tyga",
        "track:girl you loud artist:Tyga",
    ]


@pytest.mark.asyncio
async def test_search_track_prefers_fuzzy_match_within_duration(http, respx_mock):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "tracks": {
                    "items": [
                        track_payload(
                            "live",
                            title="The Less I Know the Better (Live)",
                            duration_ms=260_000,
                        ),
                        track_payload(
                            "near",
                            title="The Less I Know the Better - Remastered",
                            duration_ms=217_000,
                        ),
                        track_payload(
                            "wrong",
                            title="Something Else",
                            artist="Other",
                            duration_ms=216_320,
                        ),
                    ]
                }
            },
        )

    respx_mock.get(f"{API}/search").mock(side_effect=handler)
    client = SpotifyClient(http, fake_token)

    result = await client.search_track(
        None,
        "The Less I Know the Better",
        "Tame Impala",
        duration_ms=216_320,
    )

    assert result is not None
    assert result.spotify_id == "near"


@pytest.mark.asyncio
async def test_search_track_returns_none_when_nothing_scores(http, respx_mock):
    route = respx_mock.get(f"{API}/search").mock(
        return_value=httpx.Response(200, json={"tracks": {"items": []}})
    )
    client = SpotifyClient(http, fake_token)

    result = await client.search_track("USQE91500001", "Nope", "Nobody")

    assert result is None
    assert len(route.calls) == 3


@pytest.mark.asyncio
async def test_search_track_rejects_low_fuzzy_score(http, respx_mock):
    respx_mock.get(f"{API}/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "tracks": {
                    "items": [
                        track_payload(
                            "unrelated",
                            title="Something Else",
                            artist="Other Artist",
                        )
                    ]
                }
            },
        )
    )
    client = SpotifyClient(http, fake_token)

    result = await client.search_track(None, "Yesterday", "The Beatles")

    assert result is None
    assert client_module.MIN_FUZZY_SCORE == 90


@pytest.mark.asyncio
async def test_liked_pagination(http, respx_mock):
    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        if offset == 0:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "added_at": "2024-01-01T00:00:00Z",
                            "track": track_payload("a"),
                        }
                    ],
                    "next": f"{API}/me/tracks?limit=50&offset=1",
                },
            )
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "added_at": "2024-02-01T00:00:00Z",
                        "track": track_payload("b"),
                    }
                ],
                "next": None,
            },
        )

    route = respx_mock.get(f"{API}/me/tracks").mock(side_effect=handler)
    client = SpotifyClient(http, fake_token)

    items = [item async for item in client.iter_liked()]

    assert [item.track.spotify_id for item in items] == ["a", "b"]
    assert all(isinstance(item, TrackSourceItem) for item in items)
    assert [item.source.position for item in items] == [1, 2]
    assert {item.source.collection_type for item in items} == {"liked"}
    assert {item.source.collection_id for item in items} == {"liked"}
    assert {item.source.collection_name for item in items} == {"Избранное"}
    assert [item.source.added_at for item in items] == [
        "2024-01-01T00:00:00Z",
        "2024-02-01T00:00:00Z",
    ]
    assert [int(call.request.url.params["offset"]) for call in route.calls] == [0, 1]
    assert all(call.request.url.params["limit"] == "50" for call in route.calls)


@pytest.mark.asyncio
async def test_playlist_pagination_uses_playlist_name(http, respx_mock):
    playlist_route = respx_mock.get(f"{API}/playlists/p1").mock(
        return_value=httpx.Response(200, json={"id": "p1", "name": "Road Trip"})
    )

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        if offset == 0:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "added_at": "2024-03-01T00:00:00Z",
                            "track": track_payload("a"),
                        }
                    ],
                    "next": f"{API}/playlists/p1/items?limit=50&offset=1",
                },
            )
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "added_at": "2024-04-01T00:00:00Z",
                        "track": track_payload("b"),
                    }
                ],
                "next": None,
            },
        )

    tracks_route = respx_mock.get(f"{API}/playlists/p1/items").mock(side_effect=handler)
    client = SpotifyClient(http, fake_token)

    items = [item async for item in client.iter_playlist_tracks("p1")]

    assert [item.track.spotify_id for item in items] == ["a", "b"]
    assert [item.source.position for item in items] == [1, 2]
    assert {item.source.collection_type for item in items} == {"playlist"}
    assert {item.source.collection_id for item in items} == {"p1"}
    assert {item.source.collection_name for item in items} == {"Road Trip"}
    assert [int(call.request.url.params["offset"]) for call in tracks_route.calls] == [0, 1]
    assert all(call.request.url.params["limit"] == "50" for call in tracks_route.calls)
    assert len(playlist_route.calls) == 1


@pytest.mark.asyncio
async def test_playlist_skips_local_unavailable_and_episode_items(http, respx_mock):
    respx_mock.get(f"{API}/playlists/p1").mock(
        return_value=httpx.Response(200, json={"id": "p1", "name": "Road Trip"})
    )
    respx_mock.get(f"{API}/playlists/p1/items").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "added_at": "2024-01-01T00:00:00Z",
                        "track": {
                            "id": None,
                            "name": "Local File",
                            "is_local": True,
                        },
                    },
                    {
                        "added_at": "2024-01-02T00:00:00Z",
                        "track": {"name": "Unavailable"},
                    },
                    {
                        "added_at": "2024-01-03T00:00:00Z",
                        "track": {
                            "id": "episode-1",
                            "name": "An Episode",
                            "type": "episode",
                        },
                    },
                    {
                        "added_at": "2024-01-04T00:00:00Z",
                        "track": track_payload("b"),
                    },
                ],
                "next": None,
            },
        )
    )
    client = SpotifyClient(http, fake_token)

    items = [item async for item in client.iter_playlist_tracks("p1")]

    assert [item.track.spotify_id for item in items] == ["b"]
    assert [item.source.position for item in items] == [4]


@pytest.mark.asyncio
async def test_playlist_uses_dev_mode_items_and_item_field(http, respx_mock):
    respx_mock.get(f"{API}/playlists/p1").mock(
        return_value=httpx.Response(
            200,
            json={"id": "p1", "name": "Road Trip", "items": {"total": 1}},
        )
    )
    respx_mock.get(f"{API}/playlists/p1/items").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "added_at": "2024-03-01T00:00:00Z",
                        "item": track_payload("a"),
                    }
                ],
                "next": None,
            },
        )
    )
    client = SpotifyClient(http, fake_token)

    items = [item async for item in client.iter_playlist_tracks("p1")]

    assert [item.track.spotify_id for item in items] == ["a"]


@pytest.mark.asyncio
async def test_playlist_falls_back_to_deprecated_tracks_endpoint(http, respx_mock):
    respx_mock.get(f"{API}/playlists/p1").mock(
        return_value=httpx.Response(200, json={"id": "p1", "name": "Road Trip"})
    )
    respx_mock.get(f"{API}/playlists/p1/items").mock(
        return_value=httpx.Response(404)
    )
    respx_mock.get(f"{API}/playlists/p1/tracks").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "added_at": "2024-03-01T00:00:00Z",
                        "track": track_payload("a"),
                    }
                ],
                "next": None,
            },
        )
    )
    client = SpotifyClient(http, fake_token)

    items = [item async for item in client.iter_playlist_tracks("p1")]

    assert [item.track.spotify_id for item in items] == ["a"]


@pytest.mark.asyncio
async def test_get_playlist_maps_name(http, respx_mock):
    respx_mock.get(f"{API}/playlists/p1").mock(
        return_value=httpx.Response(
            200,
            json={"id": "p1", "name": "Road Trip", "items": {"total": 0}},
        )
    )
    client = SpotifyClient(http, fake_token)

    info = await client.get_playlist("p1")

    assert info == PlaylistInfo(id="p1", name="Road Trip", track_count=0)


@pytest.mark.asyncio
async def test_get_playlist_maps_owner_image_count_and_url(http, respx_mock):
    respx_mock.get(f"{API}/playlists/p1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "p1",
                "name": "Road Trip",
                "owner": {"display_name": "Owner"},
                "images": [{"url": "https://i.scdn.co/image/x"}],
                "tracks": {"total": 12},
                "external_urls": {
                    "spotify": "https://open.spotify.com/playlist/p1"
                },
            },
        )
    )
    client = SpotifyClient(http, fake_token)

    info = await client.get_playlist("p1")

    assert info == PlaylistInfo(
        id="p1",
        name="Road Trip",
        owner_name="Owner",
        image_url="https://i.scdn.co/image/x",
        track_count=12,
        url="https://open.spotify.com/playlist/p1",
    )


@pytest.mark.asyncio
async def test_get_playlist_tolerates_missing_optional_metadata(http, respx_mock):
    respx_mock.get(f"{API}/playlists/p1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "p1",
                "name": "Road Trip",
                "owner": {},
                "images": [],
                "tracks": {},
            },
        )
    )
    client = SpotifyClient(http, fake_token)

    info = await client.get_playlist("p1")

    assert info == PlaylistInfo(id="p1", name="Road Trip")


@pytest.mark.asyncio
async def test_429_honours_retry_after(http, respx_mock, monkeypatch):
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(client_module, "_sleep", fake_sleep)
    route = respx_mock.get(f"{API}/tracks/abc").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "2"}),
            httpx.Response(200, json=track_payload()),
        ]
    )
    client = SpotifyClient(http, fake_token)

    result = await client.get_track("abc")

    assert result.spotify_id == "abc"
    assert delays == [2.0]
    assert len(route.calls) == 2


@pytest.mark.asyncio
async def test_429_caps_huge_retry_after_at_60_seconds(http, respx_mock, monkeypatch):
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(client_module, "_sleep", fake_sleep)
    respx_mock.get(f"{API}/tracks/abc").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "3600"}),
            httpx.Response(200, json=track_payload()),
        ]
    )
    client = SpotifyClient(http, fake_token)

    await client.get_track("abc")

    assert delays == [60.0]


@pytest.mark.asyncio
async def test_429_parses_http_date_retry_after(http, respx_mock, monkeypatch):
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(client_module, "_sleep", fake_sleep)
    retry_at = format_datetime(
        datetime.now(UTC) + timedelta(seconds=120), usegmt=True
    )
    respx_mock.get(f"{API}/tracks/abc").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": retry_at}),
            httpx.Response(200, json=track_payload()),
        ]
    )
    client = SpotifyClient(http, fake_token)

    await client.get_track("abc")

    assert delays == [60.0]


@pytest.mark.asyncio
async def test_5xx_uses_exponential_backoff(http, respx_mock, monkeypatch):
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(client_module, "_sleep", fake_sleep)
    respx_mock.get(f"{API}/tracks/abc").mock(
        side_effect=[
            httpx.Response(500),
            httpx.Response(502),
            httpx.Response(200, json=track_payload()),
        ]
    )
    client = SpotifyClient(http, fake_token)

    result = await client.get_track("abc")

    assert result.spotify_id == "abc"
    assert delays == [1.0, 2.0]


@pytest.mark.asyncio
async def test_401_retries_with_forced_refresh(http, respx_mock):
    force_calls: list[bool] = []

    async def provider(*, force: bool = False) -> str:
        force_calls.append(force)
        return "fresh" if force else "stale"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == "Bearer stale":
            return httpx.Response(401)
        return httpx.Response(200, json=track_payload())

    respx_mock.get(f"{API}/tracks/abc").mock(side_effect=handler)
    client = SpotifyClient(http, provider)

    result = await client.get_track("abc")

    assert result.spotify_id == "abc"
    assert force_calls == [False, True]


@pytest.mark.asyncio
async def test_401_after_forced_refresh_raises_without_retry_loop(http, respx_mock):
    force_calls: list[bool] = []

    async def provider(*, force: bool = False) -> str:
        force_calls.append(force)
        return "same"

    route = respx_mock.get(f"{API}/tracks/abc").mock(
        return_value=httpx.Response(401)
    )
    client = SpotifyClient(http, provider)

    with pytest.raises(SpotifyAuthError, match="forced refresh"):
        await client.get_track("abc")

    assert force_calls == [False, True]
    assert len(route.calls) == 2


@pytest.mark.asyncio
async def test_client_401_forces_refresh_through_spotify_auth(
    db, settings, http, respx_mock
):
    await db.set_auth(
        TOKENS_KEY,
        json.dumps(
            {
                "access_token": "stale",
                "refresh_token": "r1",
                "expires_at": 4102444800.0,
            }
        ),
    )
    token_route = respx_mock.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "fresh",
                "refresh_token": "r2",
                "expires_in": 3600,
            },
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == "Bearer stale":
            return httpx.Response(401)
        return httpx.Response(200, json=track_payload())

    respx_mock.get(f"{API}/tracks/abc").mock(side_effect=handler)
    auth = SpotifyAuth(db, settings, http)
    client = SpotifyClient(http, auth.ensure_token)

    result = await client.get_track("abc")

    assert result.spotify_id == "abc"
    assert len(token_route.calls) == 1
    payload = json.loads(await db.get_auth(TOKENS_KEY))
    assert payload["access_token"] == "fresh"
    assert payload["refresh_token"] == "r2"


@pytest.mark.asyncio
async def test_non_retryable_error_raises(http, respx_mock):
    respx_mock.get(f"{API}/tracks/abc").mock(return_value=httpx.Response(404))
    client = SpotifyClient(http, fake_token)

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        await client.get_track("abc")

    assert exc_info.value.response.status_code == 404


def test_normalize_text_strips_case_punctuation_and_whitespace():
    from spotify_bot.spotify.normalize import normalize_text

    assert normalize_text("  The Less I Know the Better! ") == (
        "the less i know the better"
    )
    assert (
        normalize_text("Tame Impala")
        == normalize_text("TAME  IMPALA")
        == "tame impala"
    )
