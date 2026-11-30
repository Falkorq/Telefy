"""Spotify Web API client: metadata, search, pagination and rate limits."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Protocol

import httpx
from rapidfuzz import fuzz

from ..models import Track, TrackSource
from .auth import SpotifyAuthError
from .normalize import normalize_text

API_BASE = "https://api.spotify.com/v1"
MAX_RETRIES = 5
LIKED_PAGE_SIZE = 50
PLAYLIST_PAGE_SIZE = 50
DURATION_TOLERANCE_MS = 3000
MIN_FUZZY_SCORE = 90
MAX_RETRY_AFTER_SECONDS = 60.0


class TokenProvider(Protocol):
    """Callable returning an access token; ``force`` bypasses the cache."""

    async def __call__(self, *, force: bool = False) -> str: ...


_ISRC_CHARS = re.compile(r"[^A-Z0-9]+")
_PLAYLIST_URL_RE = re.compile(
    r"(?:https?://)?open\.spotify\.com/(?:intl-[a-z-]+/)?playlist/([A-Za-z0-9]+)",
    re.IGNORECASE,
)
_PLAYLIST_URI_RE = re.compile(r"spotify:playlist:([A-Za-z0-9]+)", re.IGNORECASE)
_PLAYLIST_BARE_ID_RE = re.compile(r"[A-Za-z0-9]{22}")


@dataclass(frozen=True)
class TrackSourceItem:
    track: Track
    source: TrackSource


@dataclass(frozen=True)
class PlaylistInfo:
    id: str
    name: str
    owner_name: str | None = None
    image_url: str | None = None
    track_count: int | None = None
    url: str | None = None
    contents_available: bool = True


def parse_playlist_id(text: str) -> str | None:
    """Extract a playlist id from a URL, Spotify URI or bare id.

    Accepts ``https://open.spotify.com/playlist/<id>`` (including localized
    ``/intl-xx/`` paths and query strings), ``spotify:playlist:<id>`` and a
    bare 22-character Spotify id. Returns ``None`` for anything else.
    """
    value = text.strip()
    if not value:
        return None
    match = _PLAYLIST_URL_RE.search(value) or _PLAYLIST_URI_RE.search(value)
    if match is not None:
        return match.group(1)
    if _PLAYLIST_BARE_ID_RE.fullmatch(value):
        return value
    return None


def _norm_isrc(value: str) -> str:
    return _ISRC_CHARS.sub("", value.upper())


def _search_queries(title: str, artist: str) -> list[str]:
    """Search variants from most specific to tolerant.

    Spotify's field query treats parentheses literally: a filename tag like
    ``Girl You Loud (Ft Chris Brown)`` returns nothing under ``track:`` even
    though the clean title matches. Try the raw variant first, then the
    normalized title that drops featured artists and bracketed noise.
    """
    raw_title = title.strip()
    clean_title = normalize_text(raw_title)
    artists = artist.strip()
    variants: list[str] = []
    seen: set[str] = set()
    for value in (raw_title, clean_title):
        key = value.casefold()
        if value and key not in seen:
            variants.append(value)
            seen.add(key)
    queries: list[str] = []
    if artists:
        for value in variants:
            queries.append(f"track:{value} artist:{artists}")
    for value in variants:
        queries.append(" ".join(part for part in (value, artists) if part))
    return list(dict.fromkeys(query for query in queries if query))


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _artist_name(payload: dict[str, Any]) -> str:
    artists = payload.get("artists")
    if not isinstance(artists, list):
        return ""
    names = [
        str(artist["name"])
        for artist in artists
        if isinstance(artist, dict) and artist.get("name")
    ]
    return ", ".join(names)


def _external_isrc(payload: dict[str, Any]) -> str | None:
    external_ids = payload.get("external_ids")
    if not isinstance(external_ids, dict):
        return None
    return _as_str(external_ids.get("isrc"))


def _usable_track(payload: Any) -> dict[str, Any] | None:
    """Return a playable track object, skipping local/unavailable/episodes."""
    if not isinstance(payload, dict):
        return None
    if payload.get("is_local"):
        return None
    track_type = payload.get("type")
    if track_type is not None and track_type != "track":
        return None
    track_id = payload.get("id")
    if not isinstance(track_id, str) or not track_id:
        return None
    return payload


def _track_from_json(payload: dict[str, Any]) -> Track:
    spotify_id = _as_str(payload.get("id"))
    if spotify_id is None:
        raise TypeError("Spotify track is missing a non-empty string id")

    album = payload.get("album")
    if not isinstance(album, dict):
        album = {}

    images = album.get("images")
    cover_url: str | None = None
    if isinstance(images, list) and images and isinstance(images[0], dict):
        cover_url = _as_str(images[0].get("url"))

    release_date = str(album.get("release_date") or "")
    year = (
        int(release_date[:4])
        if len(release_date) >= 4 and release_date[:4].isdigit()
        else None
    )

    external_urls = payload.get("external_urls")
    if not isinstance(external_urls, dict):
        external_urls = {}

    return Track(
        spotify_id=spotify_id,
        isrc=_external_isrc(payload),
        title=str(payload.get("name") or ""),
        artist=_artist_name(payload),
        album=_as_str(album.get("name")),
        year=year,
        duration_ms=_as_int(payload.get("duration_ms")),
        explicit=bool(payload.get("explicit", False)),
        cover_url=cover_url,
        spotify_url=_as_str(external_urls.get("spotify")),
        track_number=_as_int(payload.get("track_number")),
        disc_number=_as_int(payload.get("disc_number")),
        album_type=_as_str(album.get("album_type")),
        total_tracks=_as_int(album.get("total_tracks")),
    )


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _capped_delay(seconds: float) -> float:
    return min(MAX_RETRY_AFTER_SECONDS, max(0.0, seconds))


def _retry_after_seconds(response: httpx.Response, fallback: float) -> float:
    raw = response.headers.get("Retry-After")
    if not raw:
        return _capped_delay(fallback)
    try:
        return _capped_delay(float(raw))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return _capped_delay(fallback)
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return _capped_delay((retry_at - datetime.now(UTC)).total_seconds())


class SpotifyClient:
    """Thin Spotify Web API client with an injected token provider."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        token_provider: TokenProvider,
    ) -> None:
        self.http = http
        self.token_provider = token_provider

    async def get_track(self, track_id: str) -> Track:
        payload = await self._get_json(f"/tracks/{track_id}")
        return _track_from_json(payload)

    async def get_playlist(self, playlist_id: str) -> PlaylistInfo:
        payload = await self._get_json(f"/playlists/{playlist_id}")

        owner = payload.get("owner")
        owner_name = _as_str(owner.get("display_name")) if isinstance(owner, dict) else None

        images = payload.get("images")
        image_url: str | None = None
        if isinstance(images, list) and images and isinstance(images[0], dict):
            image_url = _as_str(images[0].get("url"))

        tracks = payload.get("items")
        if not isinstance(tracks, dict):
            tracks = payload.get("tracks")
        track_count = _as_int(tracks.get("total")) if isinstance(tracks, dict) else None
        contents_available = isinstance(tracks, dict)

        external_urls = payload.get("external_urls")
        url = (
            _as_str(external_urls.get("spotify"))
            if isinstance(external_urls, dict)
            else None
        )

        return PlaylistInfo(
            id=str(payload.get("id") or playlist_id),
            name=str(payload.get("name") or ""),
            owner_name=owner_name,
            image_url=image_url,
            track_count=track_count,
            url=url,
            contents_available=contents_available,
        )

    async def search_track(
        self,
        isrc: str | None,
        title: str,
        artist: str,
        duration_ms: int | None = None,
    ) -> Track | None:
        """Resolve a Spotify track by ISRC, then by normalized title/artist.

        ``duration_ms`` is optional because the documented three-argument
        interface has no reference duration. When a caller has one (for
        example a manual audio file), candidates outside the ±3 s window are
        discarded before fuzzy ranking.
        """
        if isrc and isrc.strip():
            wanted_isrc = _norm_isrc(isrc)
            candidates = await self._search(f"isrc:{isrc.strip()}")
            for candidate in candidates:
                candidate_isrc = _external_isrc(candidate)
                if candidate_isrc and _norm_isrc(candidate_isrc) == wanted_isrc:
                    return _track_from_json(candidate)

        if not title.strip() and not artist.strip():
            return None

        for query in _search_queries(title, artist):
            candidates = await self._search(query)
            picked = self._pick_best(candidates, title, artist, duration_ms)
            if picked is not None:
                return picked
        return None

    async def iter_liked(self) -> AsyncIterator[TrackSourceItem]:
        offset = 0
        while True:
            payload = await self._get_json(
                "/me/tracks",
                params={"limit": LIKED_PAGE_SIZE, "offset": offset},
            )
            raw_items = payload.get("items")
            items: list[Any] = raw_items if isinstance(raw_items, list) else []
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                track_payload = _usable_track(item.get("track"))
                if track_payload is None:
                    continue
                track = _track_from_json(track_payload)
                yield TrackSourceItem(
                    track=track,
                    source=TrackSource(
                        spotify_id=track.spotify_id,
                        collection_type="liked",
                        collection_id="liked",
                        collection_name="Избранное",
                        position=offset + index + 1,
                        added_at=_as_str(item.get("added_at")),
                    ),
                )
            if not items or not payload.get("next"):
                break
            offset += len(items)

    async def iter_playlist_tracks(
        self, playlist_id: str
    ) -> AsyncIterator[TrackSourceItem]:
        playlist = await self.get_playlist(playlist_id)
        offset = 0
        while True:
            payload = await self._playlist_items_page(playlist_id, offset)
            raw_items = payload.get("items")
            items: list[Any] = raw_items if isinstance(raw_items, list) else []
            for index, item in enumerate(items):
                if not isinstance(item, dict) or item.get("is_local"):
                    continue
                # Development Mode renamed ``track`` to ``item``; Extended
                # Quota responses still use the old field.
                track_payload = _usable_track(item.get("item") or item.get("track"))
                if track_payload is None:
                    continue
                track = _track_from_json(track_payload)
                yield TrackSourceItem(
                    track=track,
                    source=TrackSource(
                        spotify_id=track.spotify_id,
                        collection_type="playlist",
                        collection_id=playlist_id,
                        collection_name=playlist.name,
                        position=offset + index + 1,
                        added_at=_as_str(item.get("added_at")),
                    ),
                )
            if not items or not payload.get("next"):
                break
            offset += len(items)

    async def _playlist_items_page(
        self, playlist_id: str, offset: int
    ) -> dict[str, Any]:
        """Read playlist items, tolerating both post- and pre-2026 contracts."""
        params = {"limit": PLAYLIST_PAGE_SIZE, "offset": offset}
        try:
            return await self._get_json(
                f"/playlists/{playlist_id}/items", params=params
            )
        except httpx.HTTPStatusError as exc:
            # Extended Quota apps keep the deprecated /tracks endpoint. A
            # Development Mode app gets 403 from both when the user is not the
            # owner/collaborator; surface that second, clearer failure.
            if exc.response.status_code not in (403, 404):
                raise
            return await self._get_json(
                f"/playlists/{playlist_id}/tracks", params=params
            )

    async def _search(self, query: str) -> list[dict[str, Any]]:
        payload = await self._get_json(
            "/search",
            params={"type": "track", "limit": 5, "q": query},
        )
        tracks = payload.get("tracks")
        raw_items = tracks.get("items") if isinstance(tracks, dict) else None
        if not isinstance(raw_items, list):
            return []
        return [item for item in raw_items if isinstance(item, dict)]

    @staticmethod
    def _pick_best(
        candidates: list[dict[str, Any]],
        title: str,
        artist: str,
        duration_ms: int | None,
    ) -> Track | None:
        target_title = normalize_text(title)
        target_artist = normalize_text(artist)
        target_text = normalize_text(f"{title} {artist}")
        best: dict[str, Any] | None = None
        best_score = -1.0

        for candidate in candidates:
            if duration_ms is not None:
                candidate_duration = _as_int(candidate.get("duration_ms"))
                if candidate_duration is None:
                    continue
                if abs(candidate_duration - duration_ms) > DURATION_TOLERANCE_MS:
                    continue

            candidate_title = normalize_text(str(candidate.get("name") or ""))
            candidate_artist = normalize_text(_artist_name(candidate))
            if candidate_title == target_title and candidate_artist == target_artist:
                return _track_from_json(candidate)

            score = float(
                fuzz.token_set_ratio(
                    target_text,
                    normalize_text(
                        f"{candidate.get('name') or ''} {_artist_name(candidate)}"
                    ),
                )
            )
            if score > best_score:
                best_score = score
                best = candidate

        if best is None or best_score < MIN_FUZZY_SCORE:
            return None
        return _track_from_json(best)

    async def _get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = await self._request("GET", f"{API_BASE}{path}", params=params)
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("Spotify returned a non-object response")
        return payload

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        retries_429 = 0
        retries_5xx = 0
        refreshed = False
        force_refresh = False

        while True:
            token = await self.token_provider(force=force_refresh)
            force_refresh = False
            headers["Authorization"] = f"Bearer {token}"
            response = await self.http.request(method, url, headers=headers, **kwargs)

            if response.status_code == 429 and retries_429 < MAX_RETRIES:
                retries_429 += 1
                fallback = float(2 ** (retries_429 - 1))
                await _sleep(_retry_after_seconds(response, fallback))
                continue

            if response.status_code >= 500 and retries_5xx < MAX_RETRIES:
                retries_5xx += 1
                await _sleep(float(2 ** (retries_5xx - 1)))
                continue

            if response.status_code == 401:
                if refreshed:
                    raise SpotifyAuthError(
                        "Spotify rejected the access token after a forced refresh"
                    )
                # A cached token may look fresh locally but be revoked or
                # expired server-side, so bypass the expiry margin.
                refreshed = True
                force_refresh = True
                continue

            response.raise_for_status()
            return response
