"""Spotify PKCE authorization and token persistence tests."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import SecretStr

from spotify_bot.spotify.auth import (
    SCOPES,
    TOKEN_URL,
    TOKENS_KEY,
    PkcePair,
    SpotifyAuth,
    SpotifyAuthError,
    build_auth_url,
    create_pkce,
    exchange_code,
)


def test_create_pkce_matches_rfc7636():
    pair = create_pkce()
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(pair.verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    assert isinstance(pair, PkcePair)
    assert pair.challenge == expected
    assert 43 <= len(pair.verifier) <= 128
    assert "=" not in pair.challenge
    assert create_pkce() != pair


def test_auth_url_has_pkce_and_scopes(settings):
    pair = create_pkce()
    url = build_auth_url(settings, "state123", pair)
    parsed = urlparse(url)
    params = parse_qs(parsed.query)

    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://accounts.spotify.com/authorize"
    )
    assert params["client_id"] == ["test-client-id"]
    assert params["response_type"] == ["code"]
    assert params["redirect_uri"] == [settings.spotify_redirect_uri]
    assert params["code_challenge_method"] == ["S256"]
    assert params["code_challenge"] == [pair.challenge]
    assert params["state"] == ["state123"]
    assert params["scope"] == [" ".join(SCOPES)]
    assert set(SCOPES) == {
        "user-library-read",
        "playlist-read-private",
        "playlist-read-collaborative",
    }
    # PKCE only sends the challenge; the verifier stays local until exchange.
    assert pair.verifier not in url
    assert "user-library-read" in url
    assert "code_challenge_method=S256" in url or "code_challenge_method=S256" in url.replace(
        "%3D", "="
    )


@pytest.mark.asyncio
async def test_exchange_code_sends_pkce_fields(settings, respx_mock):
    route = respx_mock.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "access-1",
                "refresh_token": "refresh-1",
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        )
    )

    async with httpx.AsyncClient() as http:
        tokens = await exchange_code(settings, "auth-code", "verifier-1", http)

    form = parse_qs(route.calls[0].request.content.decode("utf-8"))
    assert form["grant_type"] == ["authorization_code"]
    assert form["code"] == ["auth-code"]
    assert form["redirect_uri"] == [settings.spotify_redirect_uri]
    assert form["client_id"] == ["test-client-id"]
    assert form["code_verifier"] == ["verifier-1"]
    assert form["client_secret"] == ["test-client-secret"]
    assert tokens.access_token == "access-1"
    assert tokens.refresh_token == "refresh-1"
    assert tokens.expires_at > time.time() + 3500


@pytest.mark.asyncio
async def test_exchange_code_omits_empty_client_secret(settings, respx_mock):
    public_settings = settings.model_copy(
        update={"spotify_client_secret": SecretStr("")}
    )
    route = respx_mock.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "a", "refresh_token": "r", "expires_in": 60},
        )
    )

    async with httpx.AsyncClient() as http:
        await exchange_code(public_settings, "code", "verifier", http)

    form = parse_qs(route.calls[0].request.content.decode("utf-8"))
    assert "client_secret" not in form


@pytest.mark.asyncio
async def test_refresh_persists_new_token(db, settings, respx_mock):
    route = respx_mock.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "new",
                "refresh_token": "r2",
                "expires_in": 3600,
            },
        )
    )

    async with httpx.AsyncClient() as http:
        auth = SpotifyAuth(db, settings, http)
        token = await auth.ensure_token()

    assert token == "new"
    stored = await db.get_auth(TOKENS_KEY)
    assert stored is not None
    assert "r2" in stored
    payload = json.loads(stored)
    assert payload["access_token"] == "new"
    assert payload["refresh_token"] == "r2"
    assert payload["expires_at"] > time.time() + 3500
    # Tokens belong to auth, never to the runtime flags table.
    assert await db.get_state(TOKENS_KEY) is None

    form = parse_qs(route.calls[0].request.content.decode("utf-8"))
    assert form["grant_type"] == ["refresh_token"]
    assert form["refresh_token"] == ["test-refresh-token"]
    assert form["client_id"] == ["test-client-id"]
    assert form["client_secret"] == ["test-client-secret"]


@pytest.mark.asyncio
async def test_ensure_token_reuses_fresh_cached_token(db, settings):
    await db.set_auth(
        TOKENS_KEY,
        json.dumps(
            {
                "access_token": "cached",
                "refresh_token": "r1",
                "expires_at": time.time() + 3600,
            }
        ),
    )

    async with httpx.AsyncClient() as http:
        auth = SpotifyAuth(db, settings, http)
        assert await auth.ensure_token() == "cached"
        assert await auth.ensure_token() == "cached"


@pytest.mark.asyncio
async def test_ensure_token_force_refreshes_fresh_cached_token(
    db, settings, respx_mock
):
    await db.set_auth(
        TOKENS_KEY,
        json.dumps(
            {
                "access_token": "cached",
                "refresh_token": "r1",
                "expires_at": time.time() + 3600,
            }
        ),
    )
    route = respx_mock.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "forced",
                "refresh_token": "r2",
                "expires_in": 3600,
            },
        )
    )

    async with httpx.AsyncClient() as http:
        auth = SpotifyAuth(db, settings, http)
        assert await auth.ensure_token(force=True) == "forced"

    assert len(route.calls) == 1
    payload = json.loads(await db.get_auth(TOKENS_KEY))
    assert payload["access_token"] == "forced"
    assert payload["refresh_token"] == "r2"


@pytest.mark.asyncio
async def test_ensure_token_refreshes_inside_margin_and_keeps_refresh_token(
    db, settings, respx_mock
):
    await db.set_auth(
        TOKENS_KEY,
        json.dumps(
            {
                "access_token": "old",
                "refresh_token": "r1",
                "expires_at": time.time() + 30,
            }
        ),
    )
    respx_mock.post(TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "fresh", "expires_in": 3600},
        )
    )

    async with httpx.AsyncClient() as http:
        auth = SpotifyAuth(db, settings, http)
        assert await auth.ensure_token() == "fresh"

    payload = json.loads(await db.get_auth(TOKENS_KEY))
    assert payload["access_token"] == "fresh"
    assert payload["refresh_token"] == "r1"


@pytest.mark.asyncio
async def test_ensure_token_without_tokens_or_bootstrap_raises(db, settings):
    no_bootstrap = settings.model_copy(
        update={"spotify_refresh_token": SecretStr("")}
    )

    async with httpx.AsyncClient() as http:
        auth = SpotifyAuth(db, no_bootstrap, http)
        with pytest.raises(SpotifyAuthError, match="bot auth"):
            await auth.ensure_token()


@pytest.mark.asyncio
async def test_ensure_token_rejects_corrupt_store(db, settings):
    await db.set_auth(TOKENS_KEY, "not-json")

    async with httpx.AsyncClient() as http:
        auth = SpotifyAuth(db, settings, http)
        with pytest.raises(SpotifyAuthError, match="invalid"):
            await auth.ensure_token()


@pytest.mark.asyncio
async def test_refresh_http_error_propagates_without_persisting(
    db, settings, respx_mock
):
    respx_mock.post(TOKEN_URL).mock(
        return_value=httpx.Response(400, json={"error": "invalid_grant"})
    )

    async with httpx.AsyncClient() as http:
        auth = SpotifyAuth(db, settings, http)
        with pytest.raises(httpx.HTTPStatusError):
            await auth.ensure_token()

    assert await db.get_auth(TOKENS_KEY) is None


@pytest.mark.asyncio
async def test_auth_helpers_roundtrip(db):
    assert await db.get_auth("spotify_tokens") is None
    await db.set_auth("spotify_tokens", "first")
    assert await db.get_auth("spotify_tokens") == "first"
    await db.set_auth("spotify_tokens", "second")
    assert await db.get_auth("spotify_tokens") == "second"

    row = await db.fetch_one(
        "SELECT value, updated_at FROM auth WHERE key=?", ("spotify_tokens",)
    )
    assert row is not None
    assert row["value"] == "second"
    assert row["updated_at"]
