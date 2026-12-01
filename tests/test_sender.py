"""TelegramSender publication order, cleanup and metadata tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramRetryAfter, TelegramServerError
from aiogram.types import FSInputFile
from PIL import Image

from spotify_bot.config import Settings
from spotify_bot.models import MatchReview, Track
from spotify_bot.telegram.links import ODESLI_URL, PlatformLinks, build_caption
from spotify_bot.telegram.sender import PostLink, SendError, TelegramSender

CHANNEL_ID = 200
SPOTIFY_URL = "https://open.spotify.com/track/sp-track-1"


class SenderFakeBot:
    """Bot double recording every call and allowing targeted failures."""

    def __init__(self) -> None:
        self.id = 999
        self.calls: list[str] = []
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.deleted: list[tuple[int, int]] = []
        self.dms: list[tuple[int, str]] = []
        self.dm_kwargs: list[dict[str, Any]] = []
        self.get_chat_calls: list[int] = []
        self.delete_errors: dict[int, str] = {}
        self.fail_on: str | None = None
        self.username: str | None = None
        self.thumbnail_path: Path | None = None
        self.thumbnail_size: tuple[int, int] | None = None
        self.thumbnail_format: str | None = None
        self.thumbnail_bytes = 0
        self.retry_errors: dict[str, list[Exception]] = {
            "send_photo": [],
            "send_audio": [],
        }

    async def send_photo(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        self.calls.append("send_photo")
        if self.retry_errors["send_photo"]:
            raise self.retry_errors["send_photo"].pop(0)
        if self.fail_on == "send_photo":
            raise RuntimeError("photo failed")
        self.sent.append(("send_photo", kwargs))
        return SimpleNamespace(message_id=10, chat=SimpleNamespace(id=kwargs["chat_id"]))

    async def send_audio(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        self.calls.append("send_audio")
        if self.retry_errors["send_audio"]:
            raise self.retry_errors["send_audio"].pop(0)
        thumbnail = kwargs.get("thumbnail")
        if isinstance(thumbnail, FSInputFile):
            thumb_path = Path(thumbnail.path)
            self.thumbnail_path = thumb_path
            self.thumbnail_bytes = thumb_path.stat().st_size
            with Image.open(thumb_path) as image:
                self.thumbnail_size = image.size
                self.thumbnail_format = image.format
        self.sent.append(("send_audio", kwargs))
        if self.fail_on == "send_audio":
            raise RuntimeError("audio failed")
        return SimpleNamespace(message_id=11, chat=SimpleNamespace(id=kwargs["chat_id"]))

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        self.calls.append("delete_message")
        if self.fail_on == "delete_message":
            raise RuntimeError("Bad Request: message to delete not found")
        if message_id in self.delete_errors:
            raise RuntimeError(self.delete_errors[message_id])
        self.deleted.append((chat_id, message_id))
        return True

    async def get_chat(self, chat_id: int) -> SimpleNamespace:
        self.get_chat_calls.append(chat_id)
        if self.fail_on == "get_chat":
            raise RuntimeError("chat lookup failed")
        return SimpleNamespace(id=chat_id, username=self.username)

    async def send_message(
        self, chat_id: int, text: str, **kwargs: Any
    ) -> SimpleNamespace:
        self.calls.append("send_message")
        if self.fail_on == "send_message":
            raise RuntimeError("dm failed")
        self.dms.append((chat_id, text))
        self.dm_kwargs.append(kwargs)
        return SimpleNamespace(message_id=100)


@pytest.fixture
def fake_bot() -> SenderFakeBot:
    return SenderFakeBot()


@pytest.fixture
async def sender(
    fake_bot: SenderFakeBot, settings: Settings
) -> AsyncIterator[TelegramSender]:
    async with httpx.AsyncClient() as client:
        yield TelegramSender(fake_bot, client, settings)


@pytest.fixture
def manual_track(track: Track) -> Track:
    return replace(track, spotify_url=None)


@pytest.fixture
def card(tmp_path: Path) -> Path:
    path = tmp_path / "card.png"
    path.write_bytes(b"card bytes")
    return path


@pytest.fixture
def audio(tmp_path: Path) -> Path:
    path = tmp_path / "track.mp3"
    path.write_bytes(b"audio bytes")
    return path


@pytest.fixture
def cover(tmp_path: Path) -> Path:
    path = tmp_path / "cover.png"
    Image.new("RGB", (600, 400), (120, 80, 200)).save(path)
    return path


@pytest.mark.asyncio
async def test_send_order_and_raw_delete(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    result = await sender.send_post(
        CHANNEL_ID,
        card,
        audio,
        cover,
        manual_track,
        raw_chat_id=CHANNEL_ID,
        raw_message_id=5,
    )

    assert fake_bot.calls == ["send_photo", "send_audio", "delete_message"]
    assert fake_bot.deleted == [(CHANNEL_ID, 5)]
    assert result == PostLink(
        photo_message_id=10,
        audio_message_id=11,
        url=f"https://t.me/c/{CHANNEL_ID}/10",
    )


@pytest.mark.asyncio
async def test_raw_delete_failure_warns_owner_but_post_stands(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    fake_bot.delete_errors[5] = "Forbidden: bot is not an administrator"

    result = await sender.send_post(
        CHANNEL_ID,
        card,
        audio,
        cover,
        manual_track,
        raw_chat_id=CHANNEL_ID,
        raw_message_id=5,
    )

    assert result.photo_message_id == 10
    assert result.audio_message_id == 11
    assert fake_bot.deleted == []
    assert len(fake_bot.dms) == 1
    assert fake_bot.dms[0][0] == 1
    assert "удалить не удалось" in fake_bot.dms[0][1]


@pytest.mark.asyncio
async def test_send_photo_metadata_and_caption(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    await sender.send_post(CHANNEL_ID, card, audio, cover, manual_track)

    photo = fake_bot.sent[0][1]
    assert photo["chat_id"] == CHANNEL_ID
    assert isinstance(photo["photo"], FSInputFile)
    assert Path(photo["photo"].path) == card
    assert photo["parse_mode"] == "HTML"
    assert photo["caption"] == build_caption(
        manual_track, PlatformLinks(None, None, None), has_spotify=False
    )


@pytest.mark.asyncio
async def test_send_audio_metadata_and_reply(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    await sender.send_post(CHANNEL_ID, card, audio, cover, manual_track)

    sent_audio = fake_bot.sent[1][1]
    assert sent_audio["chat_id"] == CHANNEL_ID
    assert isinstance(sent_audio["audio"], FSInputFile)
    assert Path(sent_audio["audio"].path) == audio
    assert sent_audio["performer"] == manual_track.artist
    assert sent_audio["title"] == manual_track.title
    assert sent_audio["duration"] == 216
    assert sent_audio["reply_parameters"].message_id == 10


@pytest.mark.asyncio
async def test_audio_failure_deletes_photo_and_keeps_raw(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    fake_bot.fail_on = "send_audio"

    with pytest.raises(SendError):
        await sender.send_post(
            CHANNEL_ID,
            card,
            audio,
            cover,
            manual_track,
            raw_chat_id=CHANNEL_ID,
            raw_message_id=5,
        )

    assert fake_bot.deleted == [(CHANNEL_ID, 10)]
    assert (CHANNEL_ID, 5) not in fake_bot.deleted
    assert fake_bot.calls == ["send_photo", "send_audio", "delete_message"]


@pytest.mark.asyncio
async def test_audio_failure_with_photo_delete_failure_warns_owner(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    fake_bot.fail_on = "send_audio"
    fake_bot.delete_errors[10] = "Forbidden: message can't be deleted"

    with pytest.raises(SendError):
        await sender.send_post(
            CHANNEL_ID,
            card,
            audio,
            cover,
            manual_track,
            raw_chat_id=CHANNEL_ID,
            raw_message_id=5,
        )

    assert fake_bot.deleted == []
    assert len(fake_bot.dms) == 1
    owner_id, text = fake_bot.dms[0]
    assert owner_id == 1
    assert str(CHANNEL_ID) in text
    assert "10" in text
    assert "вручную" in text


@pytest.mark.asyncio
async def test_photo_failure_leaves_raw_untouched(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    fake_bot.fail_on = "send_photo"

    with pytest.raises(SendError):
        await sender.send_post(
            CHANNEL_ID,
            card,
            audio,
            cover,
            manual_track,
            raw_chat_id=CHANNEL_ID,
            raw_message_id=5,
        )

    assert fake_bot.calls == ["send_photo"]
    assert fake_bot.deleted == []


@pytest.mark.asyncio
async def test_photo_callback_runs_before_audio(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    seen: list[int] = []

    async def on_photo_sent(message_id: int) -> None:
        seen.append(message_id)
        fake_bot.calls.append("on_photo_sent")

    await sender.send_post(
        CHANNEL_ID, card, audio, cover, manual_track, on_photo_sent=on_photo_sent
    )

    assert seen == [10]
    assert fake_bot.calls[:3] == ["send_photo", "on_photo_sent", "send_audio"]


@pytest.mark.asyncio
async def test_photo_callback_failure_deletes_photo(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    async def on_photo_sent(message_id: int) -> None:
        raise RuntimeError("db write failed")

    with pytest.raises(SendError):
        await sender.send_post(
            CHANNEL_ID,
            card,
            audio,
            cover,
            manual_track,
            raw_chat_id=CHANNEL_ID,
            raw_message_id=5,
            on_photo_sent=on_photo_sent,
        )

    assert fake_bot.deleted == [(CHANNEL_ID, 10)]
    assert "send_audio" not in fake_bot.calls


@pytest.mark.asyncio
async def test_photo_callback_failure_with_delete_failure_warns_owner(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    fake_bot.delete_errors[10] = "Forbidden: message can't be deleted"

    async def on_photo_sent(message_id: int) -> None:
        raise RuntimeError("db write failed")

    with pytest.raises(SendError):
        await sender.send_post(
            CHANNEL_ID,
            card,
            audio,
            cover,
            manual_track,
            raw_chat_id=CHANNEL_ID,
            raw_message_id=5,
            on_photo_sent=on_photo_sent,
        )

    assert len(fake_bot.dms) == 1
    _, text = fake_bot.dms[0]
    assert str(CHANNEL_ID) in text
    assert "10" in text


@pytest.mark.asyncio
async def test_audio_callback_runs_after_audio_and_receives_id(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    seen: list[int] = []

    async def on_audio_sent(message_id: int) -> None:
        seen.append(message_id)
        fake_bot.calls.append("on_audio_sent")

    await sender.send_post(
        CHANNEL_ID,
        card,
        audio,
        cover,
        manual_track,
        on_audio_sent=on_audio_sent,
    )

    assert seen == [11]
    assert fake_bot.calls == ["send_photo", "send_audio", "on_audio_sent"]


@pytest.mark.asyncio
async def test_audio_callback_failure_removes_audio_and_photo(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    async def on_audio_sent(message_id: int) -> None:
        raise RuntimeError("db write failed")

    with pytest.raises(SendError):
        await sender.send_post(
            CHANNEL_ID,
            card,
            audio,
            cover,
            manual_track,
            raw_chat_id=CHANNEL_ID,
            raw_message_id=5,
            on_audio_sent=on_audio_sent,
        )

    assert fake_bot.deleted == [(CHANNEL_ID, 11), (CHANNEL_ID, 10)]
    assert (CHANNEL_ID, 5) not in fake_bot.deleted


@pytest.mark.asyncio
async def test_retry_after_is_honored_and_capped(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("spotify_bot.telegram.sender._sleep", fake_sleep)
    fake_bot.retry_errors["send_audio"].append(
        TelegramRetryAfter(
            SimpleNamespace(__api_method__="sendAudio"), "Too Many Requests", 120
        )
    )

    result = await sender.send_post(CHANNEL_ID, card, audio, cover, manual_track)

    assert result.audio_message_id == 11
    assert fake_bot.calls == ["send_photo", "send_audio", "send_audio"]
    assert sleeps == [60]


@pytest.mark.asyncio
async def test_server_errors_exhaust_bounded_retries(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("spotify_bot.telegram.sender._sleep", fake_sleep)
    fake_bot.retry_errors["send_photo"] = [
        TelegramServerError(
            SimpleNamespace(__api_method__="sendPhoto"), "Bad Gateway"
        )
        for _ in range(5)
    ]

    with pytest.raises(SendError):
        await sender.send_post(CHANNEL_ID, card, audio, cover, manual_track)

    assert fake_bot.calls == ["send_photo"] * 5
    assert sleeps == [1.0, 2.0, 4.0, 8.0]
    assert fake_bot.deleted == []


@pytest.mark.asyncio
async def test_thumbnail_is_320_jpeg_under_200kb(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
    settings: Settings,
) -> None:
    await sender.send_post(CHANNEL_ID, card, audio, cover, manual_track)

    assert fake_bot.thumbnail_path is not None
    thumb_path = fake_bot.thumbnail_path
    assert thumb_path.parent == settings.state_dir / "tmp"
    assert fake_bot.thumbnail_bytes < 200 * 1024
    assert fake_bot.thumbnail_size == (320, 320)
    assert fake_bot.thumbnail_format == "JPEG"
    assert not thumb_path.exists()


@pytest.mark.asyncio
async def test_thumbnail_is_removed_after_audio_failure(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    manual_track: Track,
) -> None:
    fake_bot.fail_on = "send_audio"

    with pytest.raises(SendError):
        await sender.send_post(CHANNEL_ID, card, audio, cover, manual_track)

    assert fake_bot.thumbnail_path is not None
    assert not fake_bot.thumbnail_path.exists()



@pytest.mark.asyncio
async def test_no_cover_omits_thumbnail(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    manual_track: Track,
) -> None:
    await sender.send_post(CHANNEL_ID, card, audio, None, manual_track)

    assert fake_bot.sent[1][1]["thumbnail"] is None


@pytest.mark.asyncio
async def test_send_post_uses_odesli_caption(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    track: Track,
    respx_mock,
) -> None:
    respx_mock.get(ODESLI_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "linksByPlatform": {
                    "spotify": {"url": SPOTIFY_URL},
                    "appleMusic": {"url": "https://music.apple.com/x"},
                }
            },
        )
    )

    await sender.send_post(CHANNEL_ID, card, audio, cover, track)

    caption = fake_bot.sent[0][1]["caption"]
    assert '<a href="https://music.apple.com/x">Apple Music</a>' in caption
    assert "YouTube Music" not in caption
    assert "без Spotify" not in caption


@pytest.mark.asyncio
async def test_send_post_survives_odesli_failure(
    fake_bot: SenderFakeBot,
    sender: TelegramSender,
    card: Path,
    audio: Path,
    cover: Path,
    track: Track,
    respx_mock,
) -> None:
    respx_mock.get(ODESLI_URL).mock(return_value=httpx.Response(500))

    await sender.send_post(CHANNEL_ID, card, audio, cover, track)

    caption = fake_bot.sent[0][1]["caption"]
    assert f'<a href="{SPOTIFY_URL}">Spotify</a>' in caption
    assert "Apple Music" not in caption


@pytest.mark.asyncio
async def test_delete_message_not_found_is_swallowed(
    fake_bot: SenderFakeBot, sender: TelegramSender
) -> None:
    fake_bot.fail_on = "delete_message"

    assert await sender.delete_message(CHANNEL_ID, 10) is True
    assert fake_bot.deleted == []


@pytest.mark.asyncio
async def test_delete_message_success(
    fake_bot: SenderFakeBot, sender: TelegramSender
) -> None:
    assert await sender.delete_message(CHANNEL_ID, 10) is True
    assert fake_bot.deleted == [(CHANNEL_ID, 10)]


@pytest.mark.asyncio
async def test_notify_owner(fake_bot: SenderFakeBot, sender: TelegramSender) -> None:
    await sender.notify_owner("published")

    assert fake_bot.dms == [(1, "published")]


class FakeEmoji:
    def html(self, glyph: str, fallback: str | None = None) -> str:
        return f'<tg-emoji emoji-id="42">{glyph}</tg-emoji>'


@pytest.mark.asyncio
async def test_review_dm_uses_premium_emoji_and_text_buttons(
    fake_bot: SenderFakeBot, sender: TelegramSender, track: Track
) -> None:
    sender.emoji = FakeEmoji()  # type: ignore[assignment]
    review = MatchReview(
        id=7,
        spotify_id=track.spotify_id,
        video_id="abc123def45",
        url="https://www.youtube.com/watch?v=abc123def45",
        title="YouTube - <Song>",
        channel="Channel",
        duration_s=130.0,
        score=96.0,
        reason_code="duration_mismatch",
    )

    await sender.notify_owner_review(track, review)

    _, text = fake_bot.dms[0]
    assert '<tg-emoji emoji-id="42">⚠️</tg-emoji>' in text
    assert "&lt;Song&gt;" in text
    assert fake_bot.dm_kwargs[0]["parse_mode"] == ParseMode.HTML
    keyboard = fake_bot.dm_kwargs[0]["reply_markup"]
    assert keyboard.inline_keyboard[0][0].text == "Опубликовать"
    assert keyboard.inline_keyboard[0][1].text == "Пропустить"


@pytest.mark.asyncio
async def test_notify_owner_upgrades_plain_emoji(
    fake_bot: SenderFakeBot, sender: TelegramSender
) -> None:
    sender.emoji = FakeEmoji()  # type: ignore[assignment]

    await sender.notify_owner("✅ Готово")

    _, text = fake_bot.dms[0]
    assert '<tg-emoji emoji-id="42">✅</tg-emoji>' in text
    assert fake_bot.dm_kwargs[0]["parse_mode"] == ParseMode.HTML


@pytest.mark.asyncio
async def test_notify_owner_swallows_errors(
    fake_bot: SenderFakeBot, sender: TelegramSender
) -> None:
    fake_bot.fail_on = "send_message"

    await sender.notify_owner("published")

    assert fake_bot.dms == []


@pytest.mark.asyncio
async def test_post_url_public_channel_is_cached(
    fake_bot: SenderFakeBot, sender: TelegramSender
) -> None:
    fake_bot.username = "my_channel"
    chat_id = -1001234567890

    first = await sender.post_url(chat_id, 42)
    second = await sender.post_url(chat_id, 43)

    assert first == "https://t.me/my_channel/42"
    assert second == "https://t.me/my_channel/43"
    assert fake_bot.get_chat_calls == [chat_id]


@pytest.mark.asyncio
async def test_post_url_private_channel(
    fake_bot: SenderFakeBot, sender: TelegramSender
) -> None:
    fake_bot.username = None

    url = await sender.post_url(-1001234567890, 42)

    assert url == "https://t.me/c/1234567890/42"


@pytest.mark.asyncio
async def test_post_url_get_chat_failure_falls_back_to_private(
    fake_bot: SenderFakeBot, sender: TelegramSender
) -> None:
    fake_bot.fail_on = "get_chat"

    url = await sender.post_url(-1001234567890, 42)

    assert url == "https://t.me/c/1234567890/42"
    assert fake_bot.get_chat_calls == [-1001234567890]

