from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from spotify_bot.config import Settings


def test_test_channel_is_default():
    s = Settings(
        tg_bot_token="x",
        tg_channel_id=100,
        tg_test_channel_id=200,
        tg_owner_id=1,
        spotify_client_id="cid",
        spotify_client_secret="sec",
        _env_file=None,
    )
    assert s.active_channel_id == 200
    assert s.prod_enabled is False
    assert s.is_local_bot_api is True
    assert s.download_limit_mb == 2000


def test_public_api_limits():
    s = Settings(
        tg_bot_token="x",
        tg_channel_id=100,
        tg_test_channel_id=200,
        tg_owner_id=1,
        spotify_client_id="cid",
        spotify_client_secret="sec",
        use_local_bot_api=False,
        _env_file=None,
    )
    assert s.is_local_bot_api is False
    assert s.download_limit_mb == 20
    assert s.upload_limit_mb == 50


def test_prod_channel_when_enabled():
    s = Settings(
        tg_bot_token="x",
        tg_channel_id=100,
        tg_test_channel_id=200,
        tg_owner_id=1,
        spotify_client_id="cid",
        spotify_client_secret="sec",
        prod_enabled=True,
        _env_file=None,
    )
    assert s.active_channel_id == 100
    assert s.upload_limit_mb == 2000


def test_list_settings_are_parsed():
    s = Settings(
        tg_bot_token="x",
        tg_channel_id=100,
        tg_test_channel_id=200,
        tg_owner_id=1,
        spotify_client_id="cid",
        spotify_client_secret="sec",
        playlist_ids=" playlist-a, ,playlist-b ",
        audio_provider_order="local, ytdlp",
        _env_file=None,
    )
    assert s.playlist_id_list == ["playlist-a", "playlist-b"]
    assert s.provider_order == ["local", "ytdlp"]


def test_db_path_is_under_state_dir(tmp_path: Path):
    s = Settings(
        tg_bot_token="x",
        tg_channel_id=100,
        tg_test_channel_id=200,
        tg_owner_id=1,
        spotify_client_id="cid",
        spotify_client_secret="sec",
        state_dir=tmp_path,
        _env_file=None,
    )
    assert s.db_path == tmp_path / "spotify.db"


def test_defaults_and_secrets():
    s = Settings(
        tg_bot_token="x",
        tg_channel_id=100,
        tg_test_channel_id=200,
        tg_owner_id=1,
        spotify_client_id="cid",
        spotify_client_secret="super-secret-value",
        _env_file=None,
    )
    assert s.backfill_interval_min == 10
    assert s.steady_interval_h == 3
    assert s.backfill_batch_size == 1
    assert s.backfill_order == "oldest"
    assert s.spotify_poll_interval_min == 15
    assert s.coverage_target == 85
    assert s.keep_audio is True
    assert s.odesli_enabled is True
    assert s.ytdlp_search_results == 5
    assert s.ytdlp_full_info_top_n == 3
    assert s.ytdlp_min_score == 80.0
    assert s.ytdlp_search_cache_ttl_h == 24.0
    assert s.ytdlp_negative_cache_ttl_h == 6.0
    assert s.ytdlp_bot_check_cooldown_min == 60
    assert s.ytdlp_proxy is None
    assert s.ytdlp_duration_tolerance_s == 5.0
    assert s.tz == "Europe/Moscow"
    assert s.log_level == "INFO"
    assert s.spotify_refresh_token == SecretStr("")
    assert "super-secret-value" not in repr(s)


def test_ytdlp_duration_tolerance_is_bounded():
    values = {
        "tg_bot_token": "x",
        "tg_channel_id": 100,
        "tg_test_channel_id": 200,
        "tg_owner_id": 1,
        "spotify_client_id": "cid",
        "spotify_client_secret": "sec",
        "_env_file": None,
    }
    with pytest.raises(ValidationError):
        Settings(**values, ytdlp_duration_tolerance_s=9)
    with pytest.raises(ValidationError):
        Settings(**values, ytdlp_search_results=0)
