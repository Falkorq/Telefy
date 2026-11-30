"""End-to-end integration: Spotify poll to a Telegram post.

The pipeline uses the real SQLite schema, the real Spotify client/poller,
the real matching/audio-indexing code, the real card renderer and the real
Telegram sender. Only Spotify/Odesli HTTP and the Telegram bot are mocked.
"""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from spotify_bot.audio.service import AudioAcquirer
from spotify_bot.card.render import render_card
from spotify_bot.config import Settings
from spotify_bot.db import Database
from spotify_bot.models import Job, ManualIngest, Post, Track
from spotify_bot.publish import PublishService
from spotify_bot.queue import JobQueue
from spotify_bot.spotify.client import SpotifyClient
from spotify_bot.spotify.poll import SpotifyPoller
from spotify_bot.telegram.sender import SendError, TelegramSender

TESTS_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = TESTS_DIR.parent
FIXTURES = TESTS_DIR / "fixtures"
FONTS_DIR = REPO_ROOT / "FONTS"

TEST_CHANNEL = 200
PROD_CHANNEL = 100
TRACK_ID = "sp-track-1"
SPOTIFY_URL = f"https://open.spotify.com/track/{TRACK_ID}"
COVER_URL = "https://i.scdn.co/image/test-cover"
ODESLI_URL = "https://api.song.link/v1-alpha.1/links"
LIKED_URL = "https://api.spotify.com/v1/me/tracks"
DURATION_MS = 1044
RAW_MESSAGE_ID = 7
FILE_UNIQUE_ID = "fixture-unique-1"

LIKED_TRACK = {
    "id": TRACK_ID,
    "name": "The Less I Know the Better",
    "duration_ms": DURATION_MS,
    "explicit": False,
    "track_number": 7,
    "disc_number": 1,
    "external_ids": {"isrc": "USQE91500001"},
    "external_urls": {"spotify": SPOTIFY_URL},
    "artists": [{"name": "Tame Impala"}],
    "album": {
        "name": "Currents",
        "release_date": "2015-07-17",
        "album_type": "album",
        "total_tracks": 13,
        "images": [{"url": COVER_URL}],
    },
}


class FakeTelegram:
    """AsyncMock Telegram bot that records the publication calls in order."""

    def __init__(
        self,
        *,
        photo_message_id: int = 10,
        audio_message_id: int = 11,
        db: Database | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.attempts: list[str] = []
        self.deleted: list[tuple[int, int]] = []
        self.dms: list[str] = []
        self.thumbnail_sizes: list[tuple[int, int]] = []
        self.orphan_state_at_failure: dict[str, str] = {}
        self.fail_on: str | None = None
        self._db = db
        self._photo_message_id = photo_message_id
        self._audio_message_id = audio_message_id
        self.send_photo = AsyncMock(side_effect=self._send_photo)
        self.send_audio = AsyncMock(side_effect=self._send_audio)
        self.delete_message = AsyncMock(side_effect=self._delete_message)
        self.get_chat = AsyncMock(side_effect=self._get_chat)
        self.send_message = AsyncMock(side_effect=self._send_message)

    async def _send_photo(self, **_: Any) -> SimpleNamespace:
        self.calls.append("send_photo")
        return SimpleNamespace(message_id=self._photo_message_id)

    async def _send_audio(self, **kwargs: Any) -> SimpleNamespace:
        self.attempts.append("send_audio")
        thumbnail = kwargs.get("thumbnail")
        if thumbnail is not None:
            with Image.open(thumbnail.path) as image:
                self.thumbnail_sizes.append(image.size)
        if self.fail_on == "send_audio":
            if self._db is not None:
                rows = await self._db.fetch_all(
                    "SELECT key, value FROM runtime_state WHERE key LIKE 'orphan_photo:%'"
                )
                self.orphan_state_at_failure = {str(row["key"]): str(row["value"]) for row in rows}
            raise RuntimeError("telegram send_audio failed")
        self.calls.append("send_audio")
        return SimpleNamespace(message_id=self._audio_message_id)

    async def _delete_message(self, chat_id: int, message_id: int) -> bool:
        self.calls.append("delete_message")
        self.deleted.append((chat_id, message_id))
        return True

    async def _get_chat(self, chat_id: int) -> SimpleNamespace:
        return SimpleNamespace(username=None)

    async def _send_message(self, chat_id: int, text: str) -> SimpleNamespace:
        self.dms.append(text)
        return SimpleNamespace(message_id=999)


class FixtureAudioProvider:
    """Provider double that returns a copied fixture MP3."""

    def __init__(self, path: Path) -> None:
        self.name = "local"
        self.path = path

    async def acquire(self, _: Track) -> Path | None:
        return self.path


@dataclass
class Pipeline:
    settings: Settings
    db: Database
    http: httpx.AsyncClient
    bot: FakeTelegram
    provider: FixtureAudioProvider
    poller: SpotifyPoller
    queue: JobQueue
    publish: PublishService


def build_pipeline(
    db: Database,
    settings: Settings,
    http: httpx.AsyncClient,
    provider: FixtureAudioProvider,
    bot: FakeTelegram,
) -> Pipeline:
    async def token(*, force: bool = False) -> str:
        return "test-access-token"

    queue = JobQueue(db)
    sender = TelegramSender(bot, http, settings)  # type: ignore[arg-type]
    publish = PublishService(
        db,
        AudioAcquirer(
            db,
            [provider],
            settings.inbox_dir,
            ytdlp_duration_tolerance_s=settings.ytdlp_duration_tolerance_s,
        ),
        render_card,
        sender,
        settings,
        http,
        queue,
    )
    return Pipeline(
        settings=settings,
        db=db,
        http=http,
        bot=bot,
        provider=provider,
        poller=SpotifyPoller(db, SpotifyClient(http, token), settings),
        queue=queue,
        publish=publish,
    )


@pytest.fixture
def pipeline_settings(tmp_path: Path) -> Settings:
    for name in ("INBOX", "STATE"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    return Settings(
        tg_bot_token="test-bot-token",
        tg_channel_id=PROD_CHANNEL,
        tg_test_channel_id=TEST_CHANNEL,
        tg_owner_id=1,
        spotify_client_id="test-client-id",
        spotify_client_secret="test-client-secret",
        spotify_refresh_token="test-refresh-token",
        inbox_dir=tmp_path / "INBOX",
        state_dir=tmp_path / "STATE",
        fonts_dir=FONTS_DIR,
        keep_audio=True,
        _env_file=None,
    )


@pytest.fixture
def spotify_api(respx_mock: Any) -> None:
    respx_mock.get(LIKED_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "added_at": "2024-01-02T03:04:05Z",
                        "track": LIKED_TRACK,
                    }
                ],
                "next": None,
            },
        )
    )
    respx_mock.get(ODESLI_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "linksByPlatform": {
                    "spotify": {"url": SPOTIFY_URL},
                    "appleMusic": {"url": "https://music.apple.com/us/album/currents/1440833098"},
                    "youtubeMusic": {"url": "https://music.youtube.com/watch?v=test-track"},
                }
            },
        )
    )
    respx_mock.get(COVER_URL).mock(
        return_value=httpx.Response(200, content=(FIXTURES / "cover.png").read_bytes())
    )


@pytest.fixture
async def pipeline(pipeline_settings: Settings, spotify_api: None) -> AsyncIterator[Pipeline]:
    db = Database(pipeline_settings.db_path)
    await db.connect()
    await db.migrate()
    source = pipeline_settings.inbox_dir / "fixture-drop.mp3"
    shutil.copyfile(FIXTURES / "sample.mp3", source)
    provider = FixtureAudioProvider(source)
    bot = FakeTelegram(db=db)
    try:
        async with httpx.AsyncClient() as http:
            yield build_pipeline(db, pipeline_settings, http, provider, bot)
    finally:
        await db.close()


async def publish_scheduled(pipeline: Pipeline, channel_id: int) -> Post:
    result = await pipeline.poller.poll(channel_id)
    assert result.enqueued == 1
    job = await pipeline.queue.claim(channel_id)
    assert job is not None
    return await pipeline.publish.publish_job(job)


async def queue_manual_drop(pipeline: Pipeline, source: Path) -> Job:
    await pipeline.poller.poll(TEST_CHANNEL)
    await pipeline.db.record_manual_ingest(
        ManualIngest(
            ingest_key=f"{TEST_CHANNEL}:{RAW_MESSAGE_ID}",
            channel_id=TEST_CHANNEL,
            message_id=RAW_MESSAGE_ID,
            update_id=555,
            file_unique_id=FILE_UNIQUE_ID,
            spotify_id=TRACK_ID,
            raw_chat_id=TEST_CHANNEL,
            raw_message_id=RAW_MESSAGE_ID,
            status="queued",
        )
    )
    await pipeline.queue.enqueue_manual(
        TEST_CHANNEL,
        TRACK_ID,
        source,
        FILE_UNIQUE_ID,
        raw_chat_id=TEST_CHANNEL,
        raw_message_id=RAW_MESSAGE_ID,
    )
    job = await pipeline.queue.claim(TEST_CHANNEL, kind="manual")
    assert job is not None
    return job


async def test_full_pipeline_poll_to_post(pipeline: Pipeline) -> None:
    result = await pipeline.poller.poll(TEST_CHANNEL)

    assert result.added == 1
    assert result.enqueued == 1
    job = await pipeline.queue.claim(TEST_CHANNEL)
    assert job is not None
    assert job.kind == "backfill"
    assert job.spotify_id == TRACK_ID

    post = await pipeline.publish.publish_job(job)

    assert post.photo_message_id == 10
    assert post.audio_message_id == 11
    assert post.post_key == f"spotify:{TRACK_ID}"
    assert post.channel_id == TEST_CHANNEL
    assert pipeline.bot.calls == ["send_photo", "send_audio"]

    stored = await pipeline.db.get_post(TEST_CHANNEL, spotify_id=TRACK_ID)
    assert stored == post
    assert await pipeline.db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    assert (
        await pipeline.db.scalar("SELECT active FROM track_sources WHERE spotify_id=?", (TRACK_ID,))
        == 1
    )

    assert post.card_path is not None and post.card_path.is_file()
    with Image.open(post.card_path) as card:
        assert card.size == (1440, 1080)

    photo_call = pipeline.bot.send_photo.call_args.kwargs
    assert photo_call["chat_id"] == TEST_CHANNEL
    caption = photo_call["caption"]
    assert "Tame Impala" in caption
    assert "Spotify" in caption
    assert "Apple Music" in caption
    assert caption.endswith("\u2063")

    audio_call = pipeline.bot.send_audio.call_args.kwargs
    assert audio_call["chat_id"] == TEST_CHANNEL
    assert audio_call["performer"] == "Tame Impala"
    assert audio_call["duration"] == 1
    assert audio_call["reply_parameters"].message_id == 10
    assert audio_call["thumbnail"] is not None
    assert pipeline.bot.thumbnail_sizes == [(320, 320)]

    cover_cache = pipeline.settings.state_dir / "cache" / "covers" / f"{TRACK_ID}.jpg"
    assert cover_cache.is_file()

    kept = pipeline.settings.inbox_dir / f"spotify_{TRACK_ID}.mp3"
    assert kept.is_file()
    rows = await pipeline.db.fetch_all(
        "SELECT path, deleted_at FROM files WHERE matched_spotify_id=?",
        (TRACK_ID,),
    )
    live = [row for row in rows if row["deleted_at"] is None]
    assert len(live) == 1
    assert Path(live[0]["path"]) == kept
    assert any("Готово" in message for message in pipeline.bot.dms)


async def test_test_channel_post_does_not_block_prod(pipeline: Pipeline) -> None:
    test_post = await publish_scheduled(pipeline, TEST_CHANNEL)
    assert test_post.channel_id == TEST_CHANNEL

    prod_result = await pipeline.poller.poll(PROD_CHANNEL)
    assert prod_result.enqueued == 1
    prod_job = await pipeline.queue.claim(PROD_CHANNEL)
    assert prod_job is not None
    assert prod_job.channel_id == PROD_CHANNEL

    prod_post = await pipeline.publish.publish_job(prod_job)

    assert prod_post.channel_id == PROD_CHANNEL
    assert prod_post.photo_message_id == 10
    assert await pipeline.db.get_post(PROD_CHANNEL, spotify_id=TRACK_ID) is not None
    assert await pipeline.db.get_post(TEST_CHANNEL, spotify_id=TRACK_ID) == test_post
    assert pipeline.bot.calls == [
        "send_photo",
        "send_audio",
        "send_photo",
        "send_audio",
    ]
    assert await pipeline.db.scalar("SELECT COUNT(*) FROM posts") == 2

    repeated = await pipeline.poller.poll(PROD_CHANNEL)
    assert repeated.enqueued == 0
    assert await pipeline.queue.claim(PROD_CHANNEL) is None


async def test_restart_does_not_duplicate_post_or_job(pipeline: Pipeline) -> None:
    post = await publish_scheduled(pipeline, TEST_CHANNEL)
    await pipeline.db.close()

    reopened = Database(pipeline.settings.db_path)
    await reopened.connect()
    await reopened.migrate()
    bot = FakeTelegram(db=reopened)
    try:
        async with httpx.AsyncClient() as http:
            restarted = build_pipeline(reopened, pipeline.settings, http, pipeline.provider, bot)
            result = await restarted.poller.poll(TEST_CHANNEL)
            assert result.added == 0
            assert result.enqueued == 0
            assert await restarted.queue.claim(TEST_CHANNEL) is None
            assert bot.calls == []
            assert await reopened.get_post(TEST_CHANNEL, spotify_id=TRACK_ID) == post
            assert await reopened.scalar("SELECT COUNT(*) FROM posts") == 1

            # A stale job that survived a crash must be recognized as a
            # duplicate and completed without sending a second post.
            await reopened.execute(
                "UPDATE jobs SET status='pending', available_at=NULL "
                "WHERE channel_id=? AND spotify_id=?",
                (TEST_CHANNEL, TRACK_ID),
            )
            stale = await restarted.queue.claim(TEST_CHANNEL)
            assert stale is not None
            duplicate = await restarted.publish.publish_job(stale)
            assert duplicate == post
            assert bot.calls == []
            assert await reopened.scalar("SELECT COUNT(*) FROM posts") == 1
            assert (
                await reopened.scalar("SELECT status FROM jobs WHERE id=?", (stale.id,)) == "done"
            )
            assert await restarted.queue.claim(TEST_CHANNEL) is None
    finally:
        await reopened.close()


async def test_manual_drop_publishes_and_deletes_raw_post(
    pipeline: Pipeline,
) -> None:
    job = await queue_manual_drop(pipeline, pipeline.provider.path)
    assert job.kind == "manual"
    assert job.priority == 100

    post = await pipeline.publish.publish_job(job)

    assert post.post_key == f"spotify:{TRACK_ID}"
    assert pipeline.bot.calls == [
        "send_photo",
        "send_audio",
        "delete_message",
    ]
    assert (TEST_CHANNEL, RAW_MESSAGE_ID) in pipeline.bot.deleted
    assert await pipeline.db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    assert (
        await pipeline.db.scalar(
            "SELECT status FROM manual_ingest WHERE ingest_key=?",
            (f"{TEST_CHANNEL}:{RAW_MESSAGE_ID}",),
        )
        == "posted"
    )


async def test_failure_preserves_raw_post_and_cleans_orphan(
    pipeline: Pipeline,
) -> None:
    job = await queue_manual_drop(pipeline, pipeline.provider.path)
    pipeline.bot.fail_on = "send_audio"

    with pytest.raises(SendError):
        await pipeline.publish.publish_job(job)

    assert pipeline.bot.attempts == ["send_audio"]
    assert pipeline.bot.orphan_state_at_failure == {f"orphan_photo:{job.id}": f"{TEST_CHANNEL}:10"}
    assert (TEST_CHANNEL, RAW_MESSAGE_ID) not in pipeline.bot.deleted
    assert (TEST_CHANNEL, 10) in pipeline.bot.deleted
    assert await pipeline.db.get_state(f"orphan_photo:{job.id}") is None
    assert await pipeline.db.scalar("SELECT COUNT(*) FROM posts") == 0
    assert await pipeline.db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "failed"
    assert (
        await pipeline.db.scalar(
            "SELECT status FROM manual_ingest WHERE ingest_key=?",
            (f"{TEST_CHANNEL}:{RAW_MESSAGE_ID}",),
        )
        == "failed"
    )
    assert any("Ошибка" in message for message in pipeline.bot.dms)
    assert (pipeline.settings.inbox_dir / f"spotify_{TRACK_ID}.mp3").is_file()
