"""Spotify authorization and API access."""

from .auth import (
    AUTHORIZE_URL,
    SCOPES,
    TOKEN_URL,
    TOKENS_KEY,
    PkcePair,
    SpotifyAuth,
    SpotifyAuthError,
    SpotifyTokens,
    build_auth_url,
    create_pkce,
    exchange_code,
)
from .client import PlaylistInfo, SpotifyClient, TrackSourceItem

__all__ = [
    "AUTHORIZE_URL",
    "SCOPES",
    "TOKENS_KEY",
    "TOKEN_URL",
    "PkcePair",
    "PlaylistInfo",
    "SpotifyAuth",
    "SpotifyAuthError",
    "SpotifyClient",
    "SpotifyTokens",
    "TrackSourceItem",
    "build_auth_url",
    "create_pkce",
    "exchange_code",
]
