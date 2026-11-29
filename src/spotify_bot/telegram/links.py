"""Odesli platform links, Telegram caption formatting and post links."""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass

import httpx

from ..models import Track

ODESLI_URL = "https://api.song.link/v1-alpha.1/links"
ODESLI_TIMEOUT_SECONDS = 5.0
CAPTION_LIMIT = 1024
CAPTION_MARKER = "\u2063"
ELLIPSIS = "…"
MIN_ALBUM_BUDGET = 4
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
    """Build the photo caption with escaped text and real HTML links.

    The visible text is capped at :data:`CAPTION_LIMIT` UTF-16 code units,
    which is how Telegram counts captions. Album metadata is shortened first;
    if that is not enough, title and artist are truncated with an ellipsis.
    Links and the trailing marker are always preserved, and a normal-length
    track keeps the exact documented shape.
    """
    title = track.title or ""
    artist = track.artist or ""
    album = track.album or None
    duration = format_duration(track.duration_ms)

    spotify = _url(links.spotify) if has_spotify else None
    platforms: list[tuple[str, str]] = []
    if spotify is not None:
        platforms.append((spotify, "Spotify"))
        apple = _url(links.apple_music)
        if apple is not None:
            platforms.append((apple, "Apple Music"))
        youtube = _url(links.youtube_music)
        if youtube is not None:
            platforms.append((youtube, "YouTube Music"))
    labels = [label for _, label in platforms]
    no_spotify = not platforms

    base_metadata: list[str] = []
    if track.year is not None:
        base_metadata.append(str(track.year))
    if duration is not None:
        base_metadata.append(duration)

    full_header = _header(title, artist)
    metadata = ([album] if album else []) + base_metadata
    if _visible_length(full_header, metadata, labels, no_spotify) <= CAPTION_LIMIT:
        return _render_caption(full_header, metadata, platforms)

    if album:
        without_album = _visible_length(full_header, base_metadata, labels, no_spotify)
        if without_album <= CAPTION_LIMIT:
            album_overhead = 3 if base_metadata else 1
            album_budget = CAPTION_LIMIT - without_album - album_overhead
            if album_budget >= MIN_ALBUM_BUDGET:
                shortened_metadata = [_truncate(album, album_budget), *base_metadata]
                if (
                    _visible_length(
                        full_header, shortened_metadata, labels, no_spotify
                    )
                    <= CAPTION_LIMIT
                ):
                    return _render_caption(full_header, shortened_metadata, platforms)

    fixed = _visible_length("", base_metadata, labels, no_spotify)
    available = CAPTION_LIMIT - fixed
    if available < 1:
        base_metadata = []
        fixed = _visible_length("", base_metadata, labels, no_spotify)
        available = max(1, CAPTION_LIMIT - fixed)

    fitted_header = _fit_header(title, artist, available)
    return _render_caption(fitted_header, base_metadata, platforms)


def _utf16_len(value: str) -> int:
    """Length in UTF-16 code units, the unit Telegram uses for limits."""
    return len(value.encode("utf-16-le")) // 2


def _truncate(value: str, limit: int) -> str:
    """Trim ``value`` to ``limit`` code units and append an ellipsis."""
    if limit <= 0:
        return ""
    if _utf16_len(value) <= limit:
        return value
    if limit == 1:
        return ELLIPSIS

    budget = limit - _utf16_len(ELLIPSIS)
    chars: list[str] = []
    used = 0
    for char in value:
        width = _utf16_len(char)
        if used + width > budget:
            break
        chars.append(char)
        used += width
    return "".join(chars).rstrip() + ELLIPSIS


def _header(title: str, artist: str) -> str:
    if title and artist:
        return f"{title} — {artist}"
    return title or artist


def _fit_header(title: str, artist: str, limit: int) -> str:
    """Truncate title and artist so the header fits in ``limit`` code units."""
    if limit <= 0:
        return ""
    if not title:
        return _truncate(artist, limit) if artist else ""
    if not artist:
        return _truncate(title, limit)

    separator = " — "
    if _utf16_len(_header(title, artist)) <= limit:
        return _header(title, artist)

    remaining = limit - _utf16_len(separator)
    if remaining < 2:
        return _truncate(title, limit)

    title_len = _utf16_len(title)
    artist_len = _utf16_len(artist)
    title_budget = min(title_len, max(1, remaining * 2 // 3))
    artist_budget = remaining - title_budget
    if artist_len < artist_budget:
        artist_budget = artist_len
        title_budget = remaining - artist_budget
    elif title_len < title_budget:
        title_budget = title_len
        artist_budget = remaining - title_budget

    fitted_title = _truncate(title, title_budget)
    fitted_artist = _truncate(artist, artist_budget)
    return f"{fitted_title}{separator}{fitted_artist}"


def _visible_length(
    header: str,
    metadata: list[str],
    platform_labels: list[str],
    no_spotify: bool,
) -> int:
    links_text = (
        "без Spotify" if no_spotify else PLATFORM_SEPARATOR.join(platform_labels)
    )
    total = _utf16_len(header) + _utf16_len(links_text)
    total += 3 if metadata else 2
    if metadata:
        total += _utf16_len(METADATA_SEPARATOR.join(metadata))
    return total + _utf16_len(CAPTION_MARKER)


def _render_caption(
    header: str,
    metadata: list[str],
    platforms: list[tuple[str, str]],
) -> str:
    lines = [html.escape(header)]
    if metadata:
        lines.append(METADATA_SEPARATOR.join(html.escape(part) for part in metadata))
    lines.append("")
    if platforms:
        lines.append(
            PLATFORM_SEPARATOR.join(
                f'<a href="{html.escape(url, quote=True)}">{label}</a>'
                for url, label in platforms
            )
        )
    else:
        lines.append("без Spotify")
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
