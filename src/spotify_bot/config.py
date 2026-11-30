"""Application settings loaded from environment variables and ``.env``."""

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration.

    Only the values required to reach Telegram and Spotify are mandatory.
    Empty environment variables fall back to the declared defaults.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
        case_sensitive=False,
    )

    tg_bot_token: SecretStr
    tg_channel_id: int
    tg_test_channel_id: int
    tg_owner_id: int

    spotify_client_id: str
    spotify_client_secret: SecretStr
    spotify_refresh_token: SecretStr = SecretStr("")
    spotify_redirect_uri: str = "http://127.0.0.1:8888/callback"
    playlist_ids: str = ""

    inbox_dir: Path = Path("/data/inbox")
    state_dir: Path = Path("/data/state")
    fonts_dir: Path = Path("/app/FONTS")

    backfill_interval_min: int = 10
    steady_interval_h: float = 3
    backfill_batch_size: int = 1
    backfill_order: Literal["oldest", "newest", "playlist"] = "oldest"
    spotify_poll_interval_min: int = 15
    max_upload_mb: int = 2000
    keep_audio: bool = True
    coverage_target: int = 85

    audio_provider_order: str = "local,streamrip,ytdlp"
    tidal_username: str | None = None
    tidal_password: SecretStr | None = None
    qobuz_email: str | None = None
    qobuz_password: SecretStr | None = None
    deezer_arl: SecretStr | None = None
    ytdlp_cookies_file: Path | None = None
    ytdlp_search_results: int = Field(default=5, ge=1, le=20)
    ytdlp_full_info_top_n: int = Field(default=3, ge=0, le=5)
    ytdlp_min_score: float = Field(default=80.0, ge=0, le=100)
    ytdlp_search_cache_ttl_h: float = Field(default=24.0, ge=0)
    ytdlp_negative_cache_ttl_h: float = Field(default=6.0, ge=0)
    ytdlp_bot_check_cooldown_min: int = Field(default=60, ge=0)
    ytdlp_proxy: str | None = None
    # Opt-in only for yt-dlp. Local/streamrip/index stay at 3 s.
    ytdlp_duration_tolerance_s: float = Field(default=5.0, ge=3, le=8)
    streamrip_config: Path | None = None
    odesli_enabled: bool = True

    use_local_bot_api: bool = True
    local_bot_api_url: str = "http://telegram-bot-api:8081"
    telegram_api_id: int | None = None
    telegram_api_hash: SecretStr = SecretStr("")

    prod_enabled: bool = False
    tz: str = "Europe/Moscow"
    log_level: str = "INFO"

    @property
    def active_channel_id(self) -> int:
        """Channel the bot is allowed to publish to right now."""
        return self.tg_channel_id if self.prod_enabled else self.tg_test_channel_id

    @property
    def is_local_bot_api(self) -> bool:
        return self.use_local_bot_api

    @property
    def download_limit_mb(self) -> int:
        if self.is_local_bot_api:
            return self.max_upload_mb
        return 20

    @property
    def upload_limit_mb(self) -> int:
        if self.is_local_bot_api:
            return self.max_upload_mb
        return 50

    @property
    def playlist_id_list(self) -> list[str]:
        return [item.strip() for item in self.playlist_ids.split(",") if item.strip()]

    @property
    def provider_order(self) -> list[str]:
        return [item.strip() for item in self.audio_provider_order.split(",") if item.strip()]

    @property
    def db_path(self) -> Path:
        return self.state_dir / "spotify.db"


def get_settings() -> Settings:
    """Build settings from the current environment."""
    return Settings()
