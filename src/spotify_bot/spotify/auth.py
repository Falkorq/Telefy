"""Spotify OAuth 2.0 authorization-code flow with PKCE.

The access/refresh token pair lives in the SQLite ``auth`` table. The
``SPOTIFY_REFRESH_TOKEN`` environment value is only a bootstrap used when the
database has no token yet.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from ..config import Settings
from ..db import Database

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
TOKENS_KEY = "spotify_tokens"
SCOPES: tuple[str, ...] = (
    "user-library-read",
    "playlist-read-private",
    "playlist-read-collaborative",
)
EXPIRY_MARGIN_SECONDS = 60.0
DEFAULT_EXPIRES_IN = 3600


class SpotifyAuthError(RuntimeError):
    """Authorization or token-refresh failure."""


@dataclass(frozen=True)
class PkcePair:
    verifier: str
    challenge: str


@dataclass(frozen=True)
class SpotifyTokens:
    access_token: str
    refresh_token: str
    expires_at: float


def create_pkce() -> PkcePair:
    """Create an RFC 7636 verifier and its S256 challenge."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return PkcePair(verifier=verifier, challenge=challenge)


def build_auth_url(settings: Settings, state: str, pkce: PkcePair) -> str:
    """Build the Spotify consent URL for the authorization-code flow."""
    params = {
        "client_id": settings.spotify_client_id,
        "response_type": "code",
        "redirect_uri": settings.spotify_redirect_uri,
        "code_challenge_method": "S256",
        "code_challenge": pkce.challenge,
        "state": state,
        "scope": " ".join(SCOPES),
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def _client_secret(settings: Settings) -> str:
    return settings.spotify_client_secret.get_secret_value()


async def _post_token(http: httpx.AsyncClient, data: dict[str, str]) -> dict[str, Any]:
    response = await http.post(TOKEN_URL, data=data)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise SpotifyAuthError("Spotify token response is missing access_token")
    return payload


def _tokens_from_payload(
    payload: dict[str, Any], previous_refresh_token: str = ""
) -> SpotifyTokens:
    try:
        expires_in = int(payload.get("expires_in") or DEFAULT_EXPIRES_IN)
    except (TypeError, ValueError):
        expires_in = DEFAULT_EXPIRES_IN
    refresh_token = payload.get("refresh_token") or previous_refresh_token or ""
    return SpotifyTokens(
        access_token=str(payload["access_token"]),
        refresh_token=str(refresh_token),
        expires_at=time.time() + expires_in,
    )


async def exchange_code(
    settings: Settings,
    code: str,
    verifier: str,
    http: httpx.AsyncClient,
) -> SpotifyTokens:
    """Exchange a one-time authorization code for access and refresh tokens."""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.spotify_redirect_uri,
        "client_id": settings.spotify_client_id,
        "code_verifier": verifier,
    }
    secret = _client_secret(settings)
    if secret:
        data["client_secret"] = secret
    payload = await _post_token(http, data)
    return _tokens_from_payload(payload)


class SpotifyAuth:
    """Provide a valid Spotify access token, refreshing it when necessary."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        http: httpx.AsyncClient,
    ) -> None:
        self.db = db
        self.settings = settings
        self.http = http
        self._lock = asyncio.Lock()

    async def ensure_token(self, force: bool = False) -> str:
        """Return a usable access token, refreshing it if needed.

        ``force=True`` refreshes even when the cached token is still inside
        its local expiry window. The client uses it after a 401 because the
        server may have revoked or expired the token early.
        """
        async with self._lock:
            tokens = await self._load_tokens()
            if (
                not force
                and tokens is not None
                and tokens.expires_at - time.time() >= EXPIRY_MARGIN_SECONDS
            ):
                return tokens.access_token

            refresh_token = tokens.refresh_token if tokens is not None else ""
            if not refresh_token:
                refresh_token = self.settings.spotify_refresh_token.get_secret_value()
            if not refresh_token:
                raise SpotifyAuthError(
                    "Spotify is not authorized; run `bot auth` to connect an account"
                )

            refreshed = await self._refresh(refresh_token)
            return refreshed.access_token

    async def save_tokens(self, tokens: SpotifyTokens) -> None:
        """Persist the token pair in the SQLite ``auth`` table."""
        await self.db.set_auth(
            TOKENS_KEY,
            json.dumps(
                {
                    "access_token": tokens.access_token,
                    "refresh_token": tokens.refresh_token,
                    "expires_at": tokens.expires_at,
                }
            ),
        )

    async def _load_tokens(self) -> SpotifyTokens | None:
        raw = await self.db.get_auth(TOKENS_KEY)
        if not raw:
            return None
        try:
            payload = json.loads(raw)
            access_token = payload["access_token"]
            refresh_token = payload.get("refresh_token") or ""
            expires_at = float(payload.get("expires_at") or 0.0)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise SpotifyAuthError(
                "stored Spotify tokens are invalid; run `bot auth` again"
            ) from exc
        if not isinstance(access_token, str) or not access_token:
            raise SpotifyAuthError(
                "stored Spotify tokens are invalid; run `bot auth` again"
            )
        if not isinstance(refresh_token, str):
            raise SpotifyAuthError(
                "stored Spotify tokens are invalid; run `bot auth` again"
            )
        return SpotifyTokens(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
        )

    async def _refresh(self, refresh_token: str) -> SpotifyTokens:
        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.settings.spotify_client_id,
        }
        secret = _client_secret(self.settings)
        if secret:
            data["client_secret"] = secret

        payload = await _post_token(self.http, data)
        tokens = _tokens_from_payload(payload, refresh_token)
        await self.save_tokens(tokens)
        return tokens
