"""Shared fixtures for the test suite."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from spotify_bot.config import Settings
from spotify_bot.db import Database
from spotify_bot.models import AudioFile, Track


class FakeSender:
    """Small stand-in for the Telegram sender used by service-level tests."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.deleted: list[tuple[int, int]] = []
        self.dm_text = ""
        self.fail_on: str | None = None
        self.deleted_raw = False
        self.photo_message_id = 10
        self.audio_message_id = 11

    async def send_post(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        on_photo_sent = kwargs.get("on_photo_sent")
        on_audio_sent = kwargs.get("on_audio_sent")
        raw_chat_id = kwargs.get("raw_chat_id")
        raw_message_id = kwargs.get("raw_message_id")
        self.calls.append("send_photo")
        if on_photo_sent is not None:
            await on_photo_sent(self.photo_message_id)
        if self.fail_on == "send_audio":
            try:
                from spotify_bot.telegram.sender import SendError
            except ImportError:
                raise RuntimeError("send_audio failed") from None
            raise SendError("send_audio failed")
        self.calls.append("send_audio")
        if on_audio_sent is not None:
            await on_audio_sent(self.audio_message_id)
        if raw_chat_id is not None and raw_message_id is not None:
            self.deleted.append((raw_chat_id, raw_message_id))
            self.deleted_raw = True
        channel_id = args[0] if args else kwargs.get("channel_id", 0)
        return SimpleNamespace(
            photo_message_id=self.photo_message_id,
            audio_message_id=self.audio_message_id,
            url=f"https://t.me/c/{channel_id}/{self.photo_message_id}",
        )

    async def delete_message(self, channel_id: int, message_id: int) -> None:
        self.calls.append("delete_message")
        self.deleted.append((channel_id, message_id))

    async def notify_owner(self, text: str) -> None:
        self.dm_text = text

    async def post_url(self, channel_id: int, message_id: int) -> str:
        return f"https://t.me/c/{channel_id}/{message_id}"


class FakeBot:
    """Minimal aiogram Bot double for downloader tests."""

    def __init__(self) -> None:
        self.id = 999
        self.files: dict[str, SimpleNamespace] = {}
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.deleted: list[tuple[int, int]] = []

    async def get_file(self, file_id: str) -> SimpleNamespace:
        return self.files[file_id]

    async def download_file(self, file_path: str, destination: Any) -> None:
        Path(destination).write_bytes(b"downloaded audio")

    async def send_photo(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        self.sent.append(("send_photo", kwargs))
        return SimpleNamespace(message_id=10)

    async def send_audio(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        self.sent.append(("send_audio", kwargs))
        return SimpleNamespace(message_id=11)

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        self.deleted.append((chat_id, message_id))
        return True


class FakeClock:
    """Monotonic clock with manual advancement."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    inbox = tmp_path / "INBOX"
    state = tmp_path / "STATE"
    fonts = tmp_path / "FONTS"
    for directory in (inbox, state, fonts):
        directory.mkdir(parents=True, exist_ok=True)
    return Settings(
        tg_bot_token="test-bot-token",
        tg_channel_id=100,
        tg_test_channel_id=200,
        tg_owner_id=1,
        spotify_client_id="test-client-id",
        spotify_client_secret="test-client-secret",
        spotify_refresh_token="test-refresh-token",
        inbox_dir=inbox,
        state_dir=state,
        fonts_dir=fonts,
        _env_file=None,
    )


@pytest.fixture
async def db(settings: Settings) -> AsyncIterator[Database]:
    database = Database(settings.db_path)
    await database.connect()
    await database.migrate()
    try:
        yield database
    finally:
        await database.close()


@pytest.fixture
def track() -> Track:
    return Track(
        spotify_id="sp-track-1",
        isrc="USQE91500001",
        title="The Less I Know the Better",
        artist="Tame Impala",
        album="Currents",
        year=2015,
        duration_ms=216_000,
        explicit=False,
        cover_url="https://i.scdn.co/image/cover-1",
        spotify_url="https://open.spotify.com/track/sp-track-1",
        track_number=1,
        disc_number=1,
        album_type="album",
        total_tracks=13,
        added_at="2024-01-02T03:04:05+00:00",
    )


@pytest.fixture
def audio_file(tmp_path: Path, track: Track) -> AudioFile:
    path = tmp_path / "INBOX" / f"{track.spotify_id}.m4a"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake audio data")
    return AudioFile(
        path=path,
        isrc=track.isrc,
        title=track.title,
        artist=track.artist,
        duration_s=(track.duration_ms or 0) / 1000,
        codec="aac",
        bitrate=320_000,
        size=path.stat().st_size,
        source="local",
        created_at="2024-01-02T03:04:05+00:00",
    )


@pytest.fixture
def card_data(track: Track) -> Any:
    # Imported lazily: the card module is built in a later task.
    from importlib import import_module

    card_type = None
    for module_name in (
        "spotify_bot.card.layout",
        "spotify_bot.card.render",
        "spotify_bot.card",
    ):
        try:
            card_type = import_module(module_name).CardData
            break
        except (ImportError, AttributeError):
            continue
    if card_type is None:
        raise ImportError("CardData is not available yet")

    return card_type(
        title=track.title,
        artist=track.artist,
        album=track.album,
        year=track.year,
        duration_s=(track.duration_ms or 0) // 1000,
        explicit=track.explicit,
        cover_path=None,
        source_icon="favorite",
        source_name="Избранное",
        track_position=1,
        track_number=track.track_number,
        total_tracks=track.total_tracks,
        disc_number=track.disc_number,
        album_type=track.album_type,
        quality_label="AAC 320",
    )


@pytest.fixture
def fake_sender() -> FakeSender:
    return FakeSender()


@pytest.fixture
def fake_bot() -> FakeBot:
    return FakeBot()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
