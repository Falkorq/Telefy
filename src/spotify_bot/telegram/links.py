"""Odesli platform links, Telegram caption formatting and post links."""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass

import httpx

from ..models import Track

ODESLI_URL = "https://api.song.link/v1-alpha.1/links"
ODESLI_TIMEOUT_SECONDS = 5.0
CAPTION_MARKER = "\u2063"
PLATFORM_SEPARATOR = " · "
METADATA_SEPARATOR = " · "

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PlatformLinks:
    """Real streaming links for a track; ``None`` means the platform has none."""

    spotify: str | None
    apple_music: str | None
    youtube_music: str | None
    tidal: str | None = None
    qobuz: str | None = None
    deezer: str | None = None


def _url(value: object) -> str | None:
    """Accept only absolute HTTP(S) URLs; never invent a link."""
    if not isinstance(value, str):
        return None
    url = value.strip()
    if not url.lower().startswith(("http://", "https://")):
        return None
    return url


def _platform_url(links_by_platform: object, key: str) -> str | None:
    if not isinstance(links_by_platform, dict):
        return None
    entry = links_by_platform.get(key)
    if not isinstance(entry, dict):
        return None
    return _url(entry.get("url"))


async def fetch_platform_links(
    spotify_url: str, http: httpx.AsyncClient
) -> PlatformLinks:
    """Resolve real platform links through Odesli.

    Any failure (timeout, HTTP error, malformed payload) degrades to the
    Spotify link we already know, so the caption never carries invented URLs.
    """
    fallback = PlatformLinks(spotify=spotify_url or None, apple_music=None, youtube_music=None)
    if not spotify_url:
        return fallback

    try:
        response = await http.get(
            ODESLI_URL,
            params={"url": spotify_url},
            timeout=ODESLI_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - link enrichment is strictly best-effort
        logger.warning("Odesli lookup failed for %s: %s", spotify_url, exc)
        return fallback

    if not isinstance(payload, dict):
        logger.warning("Odesli returned a non-object payload for %s", spotify_url)
        return fallback

    links_by_platform = payload.get("linksByPlatform")
    return PlatformLinks(
        spotify=_platform_url(links_by_platform, "spotify") or spotify_url,
        apple_music=_platform_url(links_by_platform, "appleMusic"),
        youtube_music=_platform_url(links_by_platform, "youtubeMusic"),
        tidal=_platform_url(links_by_platform, "tidal"),
        qobuz=_platform_url(links_by_platform, "qobuz"),
        deezer=_platform_url(links_by_platform, "deezer"),
    )


def format_duration(duration_ms: int | None) -> str | None:
    """Format milliseconds as ``m:ss``; ``None`` when the duration is unknown."""
    if duration_ms is None:
        return None
    total_seconds = max(0, duration_ms // 1000)
    return f"{total_seconds // 60}:{total_seconds % 60:02d}"


def build_caption(track: Track, links: PlatformLinks, has_spotify: bool = True) -> str:
    """Build the photo caption with escaped text and real HTML links."""
    title = html.escape(track.title)
    artist = html.escape(track.artist)
    if title and artist:
        header = f"{title} — {artist}"
    else:
        header = title or artist

    metadata: list[str] = []
    if track.album:
        metadata.append(html.escape(track.album))
    if track.year is not None:
        metadata.append(str(track.year))
    duration = format_duration(track.duration_ms)
    if duration is not None:
        metadata.append(duration)

    lines = [header]
    if metadata:
        lines.append(METADATA_SEPARATOR.join(metadata))
    lines.append("")

    spotify = _url(links.spotify) if has_spotify else None
    if spotify is None:
        lines.append("без Spotify")
    else:
        platforms = [
            (spotify, "Spotify"),
            (_url(links.apple_music), "Apple Music"),
            (_url(links.youtube_music), "YouTube Music"),
        ]
        rendered = [
            f'<a href="{html.escape(url, quote=True)}">{label}</a>'
            for url, label in platforms
            if url is not None
        ]
        lines.append(PLATFORM_SEPARATOR.join(rendered))

    return "\n".join(lines) + CAPTION_MARKER


def format_post_link(chat_id: int, username: str | None, message_id: int) -> str:
    """Public ``t.me/<username>/<id>`` or private ``t.me/c/<id>/<id>`` link."""
    clean_username = (username or "").strip().lstrip("@")
    if clean_username:
        return f"https://t.me/{clean_username}/{message_id}"

    raw_chat_id = str(abs(chat_id))
    if raw_chat_id.startswith("100") and len(raw_chat_id) > 3:
        raw_chat_id = raw_chat_id[3:]
    return f"https://t.me/c/{raw_chat_id}/{message_id}"
