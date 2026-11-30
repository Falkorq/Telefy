"""PublishService: audio resolution, card data, post lifecycle and failures."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mutagen.id3 import ID3, TALB, TDRC, TIT2, TPE1, TSRC

from spotify_bot.audio.analyze import analyze_file
from spotify_bot.audio.service import AcquiredAudio
from spotify_bot.card.layout import CardData
from spotify_bot.config import Settings
from spotify_bot.db import Database
from spotify_bot.models import (
    AudioFile,
    Job,
    ManualIngest,
    Post,
    Track,
    TrackSource,
    utcnow_iso,
)
from spotify_bot.pause import PublishPaused
from spotify_bot.publish import PublishError, PublishService, track_from_file
from spotify_bot.queue import JobQueue
from spotify_bot.scheduler import Scheduler
from spotify_bot.telegram.health import HealthState
from spotify_bot.telegram.sender import SendError

CHANNEL_ID = 200
# A valid MPEG-1 Layer III frame header (128 kbps, 44.1 kHz) plus padding.
_MP3_FRAME = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\x00" * 413


def write_mp3(
    path: Path,
    *,
    title: str = "Track",
    artist: str = "Artist",
    album: str = "Album",
    year: str = "2024",
    isrc: str = "USQE91500001",
) -> Path:
    """Write a tiny but mutagen-readable MP3 with the given tags."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_MP3_FRAME * 40)
    id3 = ID3()
    id3.add(TIT2(encoding=3, text=title))
    id3.add(TPE1(encoding=3, text=artist))
    id3.add(TALB(encoding=3, text=album))
    id3.add(TDRC(encoding=3, text=year))
    id3.add(TSRC(encoding=3, text=isrc))
    id3.save(path)
    return path


class FakeRenderer:
    """Records CardData and writes a stand-in PNG."""

    def __init__(self) -> None:
        self.calls: list[CardData] = []
        self.error: Exception | None = None

    def __call__(self, data: CardData, fonts_dir: Path, out: Path) -> Path:
        if self.error is not None:
            raise self.error
        self.calls.append(data)
        out = Path(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"card")
        return out


class FakeAcquirer:
    """Returns one prepared path, or ``None`` for a missing track."""

    def __init__(self) -> None:
        self.path: Path | None = None
        self.calls: list[Track] = []

    async def acquire(self, track: Track) -> AcquiredAudio | None:
        self.calls.append(track)
        if self.path is None:
            return None
        return AcquiredAudio(path=self.path, file=analyze_file(self.path))


async def _no_cover(track: Track, http: Any, cache_dir: Path) -> None:
    return None


async def _identity_audio(
    path: Path, max_mb: int, target_bitrate: int = 320
) -> Path:
    return Path(path)


@pytest.fixture
async def fake_services(
    db: Database,
    settings: Settings,
    fake_sender: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    monkeypatch.setattr("spotify_bot.publish.fetch_cover", _no_cover)
    monkeypatch.setattr("spotify_bot.publish.ensure_playable_audio", _identity_audio)
    renderer = FakeRenderer()
    acquirer = FakeAcquirer()
    async with httpx.AsyncClient() as http:
        service = PublishService(
            db, acquirer, renderer, fake_sender, settings, http
        )
        yield SimpleNamespace(
            service=service,
            sender=fake_sender,
            acquirer=acquirer,
            renderer=renderer,
        )


async def _scheduled_job(
    db: Database,
    track: Track,
    *,
    kind: str = "steady",
    order_key: int = 0,
) -> Job:
    await db.upsert_track(track)
    if not await db.scalar(
        "SELECT 1 FROM track_sources WHERE spotify_id=? AND active=1",
        (track.spotify_id,),
    ):
        await db.upsert_source(
            TrackSource(
                spotify_id=track.spotify_id,
                collection_type="liked",
                collection_id="liked",
                collection_name="Избранное",
                position=1,
            )
        )
    queue = JobQueue(db)
    await queue.enqueue_scheduled(CHANNEL_ID, track, kind, order_key)  # type: ignore[arg-type]
    job = await queue.claim(CHANNEL_ID)
    assert job is not None
    return job


async def _manual_job(
    db: Database,
    file_path: Path,
    *,
    spotify_id: str | None = None,
    file_unique_id: str = "u1",
    raw_message_id: int | None = 7,
) -> Job:
    await db.insert_job(
        Job(
            channel_id=CHANNEL_ID,
            spotify_id=spotify_id,
            file_path=file_path,
            file_unique_id=file_unique_id,
            kind="manual",
            priority=100,
            raw_chat_id=CHANNEL_ID if raw_message_id is not None else None,
            raw_message_id=raw_message_id,
        )
    )
    job = await JobQueue(db).claim(CHANNEL_ID, kind="manual")
    assert job is not None
    return job


async def _record_ingest(
    db: Database,
    *,
    ingest_key: str = "200:7",
    message_id: int = 7,
    file_unique_id: str = "u1",
) -> None:
    await db.record_manual_ingest(
        ManualIngest(
            ingest_key=ingest_key,
            channel_id=CHANNEL_ID,
            message_id=message_id,
            file_unique_id=file_unique_id,
            status="queued",
        )
    )


def test_track_from_file_uses_tags_and_fallbacks(tmp_path: Path) -> None:
    file = AudioFile(
        path=tmp_path / "untitled.mp3",
        isrc="USQE91500001",
        title=None,
        artist=None,
        duration_s=12.54,
        codec="MP3",
        bitrate=320_000,
        source="manual",
    )

    track = track_from_file(file)

    assert track.spotify_id == ""
    assert track.isrc == "USQE91500001"
    assert track.title == "untitled"
    assert track.artist == "Неизвестный исполнитель"
    assert track.duration_ms == 12_540
    assert track.spotify_url is None
    assert track.album is None


@pytest.mark.asyncio
async def test_publish_spotify_job_posts_audio_card_and_post(
    db: Database,
    settings: Settings,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
) -> None:
    await db.upsert_track(track)
    await db.upsert_source(
        TrackSource(
            spotify_id=track.spotify_id,
            collection_type="liked",
            collection_name="Избранное",
            position=5,
        )
    )
    source_audio = write_mp3(tmp_path / "download.mp3", title=track.title)
    fake_services.acquirer.path = source_audio
    job = await _scheduled_job(db, track, kind="steady", order_key=1)

    post = await fake_services.service.publish_job(job)

    assert fake_services.sender.calls == ["send_photo", "send_audio"]
    assert post.channel_id == CHANNEL_ID
    assert post.post_key == f"spotify:{track.spotify_id}"
    assert post.spotify_id == track.spotify_id
    assert post.file_unique_id is None
    assert post.photo_message_id == 10
    assert post.audio_message_id == 11
    assert post.card_path is not None and post.card_path.is_file()

    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    stored = await db.get_post(CHANNEL_ID, spotify_id=track.spotify_id)
    assert stored == post
    assert await db.get_state("last_publish") == post.posted_at
    assert await db.get_state(f"orphan_photo:{job.id}") is None
    assert "Готово" in fake_services.sender.dm_text
    assert "http" in fake_services.sender.dm_text

    kept = settings.inbox_dir / f"spotify_{track.spotify_id}.mp3"
    assert kept.is_file()
    rows = await db.fetch_all("SELECT * FROM files")
    assert len(rows) == 1
    assert Path(rows[0]["path"]) == kept
    assert rows[0]["matched_spotify_id"] == track.spotify_id
    assert rows[0]["source"] == "local"

    card = fake_services.renderer.calls[0]
    assert card.title == track.title
    assert card.artist == track.artist
    assert card.source_icon == "favorite"
    assert card.source_name == "Избранное"
    assert card.track_position == 5
    assert card.quality_label == "MP3 128"


@pytest.mark.asyncio
async def test_publish_keeps_playlist_source_on_card(
    db: Database,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
) -> None:
    await db.upsert_track(track)
    await db.upsert_source(
        TrackSource(
            spotify_id=track.spotify_id,
            collection_type="playlist",
            collection_id="playlist-1",
            collection_name="Долгие поездки",
            position=2,
        )
    )
    fake_services.acquirer.path = write_mp3(tmp_path / "download.mp3")
    job = await _scheduled_job(db, track, kind="backfill", order_key=2)

    await fake_services.service.publish_job(job)

    card = fake_services.renderer.calls[0]
    assert card.source_icon == "queue_music"
    assert card.source_name == "Долгие поездки"
    assert card.track_position == 2


@pytest.mark.asyncio
async def test_publish_manual_drop_uses_file_key_updates_ingest_and_cleans_raw(
    db: Database,
    settings: Settings,
    fake_services: Any,
) -> None:
    source_audio = write_mp3(
        settings.inbox_dir / "u1.mp3",
        title="Raw title",
        artist="Raw artist",
        album="Raw album",
        isrc="RAWISRC",
    )
    await _record_ingest(db)
    job = await _manual_job(db, source_audio, spotify_id=None)

    assert job.raw_chat_id == CHANNEL_ID
    assert job.raw_message_id == 7

    post = await fake_services.service.publish_job(job)

    assert fake_services.sender.calls == ["send_photo", "send_audio"]
    assert fake_services.sender.deleted_raw is True
    assert (CHANNEL_ID, 7) in fake_services.sender.deleted
    assert post.post_key == "file:u1"
    assert post.spotify_id is None
    assert post.file_unique_id == "u1"
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "posted"
    )
    assert await db.get_state(f"orphan_photo:{job.id}") is None

    kept = settings.inbox_dir / "file_u1.mp3"
    assert kept.is_file()
    assert not source_audio.exists()
    rows = await db.fetch_all("SELECT * FROM files")
    assert len(rows) == 1
    assert Path(rows[0]["path"]) == kept
    assert rows[0]["matched_spotify_id"] is None
    assert rows[0]["source"] == "local"

    card = fake_services.renderer.calls[0]
    assert card.title == "Raw title"
    assert card.artist == "Raw artist"
    assert card.source_icon == "download"
    assert card.source_name == "Из канала"
    assert card.track_position == 1


@pytest.mark.asyncio
async def test_manual_spotify_drop_uses_channel_panel_and_global_position(
    db: Database,
    settings: Settings,
    track: Track,
    fake_services: Any,
) -> None:
    track = replace(track, duration_ms=1_040)
    await db.upsert_track(track)
    await db.upsert_source(
        TrackSource(
            spotify_id=track.spotify_id,
            collection_type="liked",
            collection_name="Избранное",
            position=5,
        )
    )
    await db.insert_post(
        Post(
            channel_id=CHANNEL_ID,
            post_key="file:previous",
            file_unique_id="previous",
            posted_at=utcnow_iso(),
        )
    )
    source_audio = write_mp3(
        settings.inbox_dir / "u1.mp3",
        title=track.title,
        artist=track.artist,
    )
    await _record_ingest(db)
    job = await _manual_job(
        db,
        source_audio,
        spotify_id=track.spotify_id,
        file_unique_id="u1",
    )

    post = await fake_services.service.publish_job(job)

    card = fake_services.renderer.calls[0]
    assert card.source_icon == "download"
    assert card.source_name == "Из канала"
    assert card.track_position == 2
    assert post.post_key == f"spotify:{track.spotify_id}"


@pytest.mark.asyncio
async def test_publish_audio_failure_keeps_raw_and_marks_job_and_ingest_failed(
    db: Database,
    settings: Settings,
    fake_services: Any,
) -> None:
    source_audio = write_mp3(settings.inbox_dir / "u1.mp3")
    await _record_ingest(db)
    job = await _manual_job(db, source_audio, spotify_id=None)
    fake_services.sender.fail_on = "send_audio"

    with pytest.raises(SendError):
        await fake_services.service.publish_job(job)

    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "failed"
    assert await db.scalar("SELECT attempts FROM jobs WHERE id=?", (job.id,)) == 1
    assert await db.scalar("SELECT COUNT(*) FROM posts") == 0
    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "failed"
    )
    assert fake_services.sender.deleted_raw is False
    assert fake_services.sender.deleted == [(CHANNEL_ID, 10)]
    assert await db.get_state(f"orphan_photo:{job.id}") is None
    assert fake_services.sender.dm_text
    assert "ошибка" in fake_services.sender.dm_text.lower()


@pytest.mark.asyncio
async def test_paused_job_is_released_without_failure(
    db: Database,
    track: Track,
    fake_services: Any,
) -> None:
    await db.set_state("control:paused", "1")
    job = await _scheduled_job(db, track, kind="steady")

    with pytest.raises(PublishPaused):
        await fake_services.service.publish_job(job)

    row = await db.fetch_one(
        "SELECT status, attempts, last_error FROM jobs WHERE id=?", (job.id,)
    )
    assert row == {"status": "pending", "attempts": 0, "last_error": None}
    assert fake_services.renderer.calls == []


@pytest.mark.asyncio
async def test_publish_missing_audio_marks_job_missing(
    db: Database,
    track: Track,
    fake_services: Any,
) -> None:
    job = await _scheduled_job(db, track, kind="steady")

    with pytest.raises(PublishError):
        await fake_services.service.publish_job(job)

    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "missing"
    assert await db.scalar("SELECT COUNT(*) FROM posts") == 0
    assert fake_services.sender.calls == []
    assert "Не удалось найти проверенную аудиоверсию" in fake_services.sender.dm_text
    assert "поиск не дал" in fake_services.sender.dm_text
    assert track.spotify_id not in fake_services.sender.dm_text


@pytest.mark.asyncio
async def test_publish_rejects_manual_file_with_wrong_duration(
    db: Database,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
) -> None:
    await db.upsert_track(track)
    source_audio = write_mp3(tmp_path / "wrong.mp3")
    await _record_ingest(db)
    job = await _manual_job(
        db, source_audio, spotify_id=track.spotify_id, file_unique_id="u1"
    )

    with pytest.raises(PublishError, match="duration"):
        await fake_services.service.publish_job(job)

    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "failed"
    assert await db.scalar("SELECT COUNT(*) FROM posts") == 0
    assert fake_services.sender.calls == []
    assert fake_services.sender.deleted_raw is False
    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "failed"
    )


@pytest.mark.asyncio
async def test_publish_accepts_manual_file_within_duration_window(
    db: Database,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
) -> None:
    track = replace(track, duration_ms=1_040)
    await db.upsert_track(track)
    source_audio = write_mp3(tmp_path / "drop.mp3", title="File title")
    job = await _manual_job(
        db,
        source_audio,
        spotify_id=track.spotify_id,
        file_unique_id="u2",
        raw_message_id=None,
    )

    post = await fake_services.service.publish_job(job)

    assert post.post_key == f"spotify:{track.spotify_id}"
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    card = fake_services.renderer.calls[0]
    assert card.title == track.title
    assert card.source_icon == "download"


@pytest.mark.asyncio
async def test_keep_audio_false_deletes_audio_and_records_history(
    db: Database,
    settings: Settings,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "keep_audio", False)
    source_audio = write_mp3(tmp_path / "download.mp3")
    fake_services.acquirer.path = source_audio
    job = await _scheduled_job(db, track, kind="steady")

    post = await fake_services.service.publish_job(job)

    assert post.photo_message_id == 10
    assert not source_audio.exists()
    assert not (settings.inbox_dir / f"spotify_{track.spotify_id}.mp3").exists()
    rows = await db.fetch_all("SELECT * FROM files")
    assert len(rows) == 1
    assert Path(rows[0]["path"]) == source_audio
    assert rows[0]["matched_spotify_id"] == track.spotify_id
    assert rows[0]["source"] == "local"
    assert rows[0]["deleted_at"] is not None


@pytest.mark.asyncio
async def test_render_failure_fails_job_without_posting(
    db: Database,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
) -> None:
    fake_services.acquirer.path = write_mp3(tmp_path / "download.mp3")
    fake_services.renderer.error = RuntimeError("render exploded")
    job = await _scheduled_job(db, track, kind="steady")

    with pytest.raises(RuntimeError, match="render exploded"):
        await fake_services.service.publish_job(job)

    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "failed"
    assert fake_services.sender.calls == []
    assert "ошибка" in fake_services.sender.dm_text.lower()


@pytest.mark.asyncio
async def test_keep_audio_false_failure_keeps_audio_for_retry(
    db: Database,
    settings: Settings,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "keep_audio", False)
    source_audio = write_mp3(tmp_path / "download.mp3")
    fake_services.acquirer.path = source_audio
    fake_services.sender.fail_on = "send_audio"
    job = await _scheduled_job(db, track, kind="steady")

    with pytest.raises(SendError):
        await fake_services.service.publish_job(job)

    assert source_audio.is_file()
    assert await db.scalar("SELECT COUNT(*) FROM files") == 0
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "failed"


@pytest.mark.asyncio
async def test_manual_job_retries_after_keep_audio_move(
    db: Database,
    settings: Settings,
    fake_services: Any,
) -> None:
    source_audio = write_mp3(settings.inbox_dir / "u1.mp3", title="Raw title")
    await _record_ingest(db)
    job = await _manual_job(db, source_audio, spotify_id=None)
    fake_services.sender.fail_on = "send_audio"

    with pytest.raises(SendError):
        await fake_services.service.publish_job(job)

    moved = settings.inbox_dir / "file_u1.mp3"
    row = await db.fetch_one("SELECT file_path, status FROM jobs WHERE id=?", (job.id,))
    assert row is not None
    assert Path(row["file_path"]) == moved
    assert row["status"] == "failed"
    assert moved.is_file()
    assert not source_audio.exists()

    await db.execute(
        "UPDATE jobs SET status='pending', attempts=0, available_at=NULL "
        "WHERE id=?",
        (job.id,),
    )
    retry = await JobQueue(db).claim(CHANNEL_ID, kind="manual")
    assert retry is not None
    assert retry.file_path == moved
    fake_services.sender.fail_on = None
    fake_services.sender.calls.clear()

    post = await fake_services.service.publish_job(retry)

    assert post.post_key == "file:u1"
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    assert fake_services.sender.calls == ["send_photo", "send_audio"]


@pytest.mark.asyncio
async def test_existing_post_skips_send_and_marks_job_done(
    db: Database,
    settings: Settings,
    fake_services: Any,
) -> None:
    existing = Post(
        channel_id=CHANNEL_ID,
        post_key="file:u1",
        file_unique_id="u1",
        photo_message_id=10,
        audio_message_id=11,
        posted_at=utcnow_iso(),
    )
    await db.insert_post(existing)
    await _record_ingest(db)
    job = await _manual_job(
        db,
        settings.inbox_dir / "missing.mp3",
        spotify_id=None,
        file_unique_id="u1",
    )

    post = await fake_services.service.publish_job(job)

    assert post == existing
    assert fake_services.sender.calls == ["delete_message"]
    assert (CHANNEL_ID, 7) in fake_services.sender.deleted
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "posted"
    )
    assert "Уже" in fake_services.sender.dm_text


@pytest.mark.asyncio
async def test_duplicate_complete_keeps_photo_and_marks_job_done(
    db: Database,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_services.acquirer.path = write_mp3(tmp_path / "download.mp3")
    job = await _scheduled_job(db, track, kind="steady")

    async def duplicate_complete(job_id: int, post: Post) -> None:
        raise sqlite3.IntegrityError("UNIQUE constraint failed: posts")

    monkeypatch.setattr(
        fake_services.service.queue, "complete", duplicate_complete
    )

    post = await fake_services.service.publish_job(job)

    assert post.photo_message_id == 10
    assert (CHANNEL_ID, 10) not in fake_services.sender.deleted
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    assert "Ошибка" not in fake_services.sender.dm_text


@pytest.mark.asyncio
async def test_retry_with_audio_intent_finalizes_without_resending(
    db: Database,
    track: Track,
    fake_services: Any,
) -> None:
    job = await _scheduled_job(db, track, kind="steady")
    state = {
        "job_id": job.id,
        "channel_id": CHANNEL_ID,
        "post_key": f"spotify:{track.spotify_id}",
        "spotify_id": track.spotify_id,
        "file_unique_id": None,
        "card_path": None,
        "raw_chat_id": None,
        "raw_message_id": None,
        "photo_message_id": 10,
        "audio_message_id": 11,
        "stage": "audio",
        "posted_at": utcnow_iso(),
    }
    await db.set_state(f"sending:{job.id}", json.dumps(state))

    post = await fake_services.service.publish_job(job)

    assert post.photo_message_id == 10
    assert post.audio_message_id == 11
    assert fake_services.sender.calls == []
    assert await db.scalar("SELECT COUNT(*) FROM posts") == 1
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    assert await db.get_state(f"sending:{job.id}") is None


@pytest.mark.asyncio
async def test_crash_after_audio_recovers_post_without_deleting_photo(
    db: Database,
    settings: Settings,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_services.acquirer.path = write_mp3(tmp_path / "download.mp3")
    job = await _scheduled_job(db, track, kind="steady")

    async def crash(*args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(fake_services.service, "_complete_job", crash)
    with pytest.raises(KeyboardInterrupt):
        await fake_services.service.publish_job(job)

    raw_state = await db.get_state(f"sending:{job.id}")
    assert raw_state is not None
    state = json.loads(raw_state)
    assert state["stage"] == "audio"
    assert state["photo_message_id"] == 10
    assert state["audio_message_id"] == 11
    assert await db.scalar("SELECT COUNT(*) FROM posts") == 0
    assert (CHANNEL_ID, 10) not in fake_services.sender.deleted

    publisher = SimpleNamespace(sender=fake_services.sender)
    scheduler = Scheduler(
        db,
        JobQueue(db),
        publisher,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        settings,
        HealthState(),
    )
    await scheduler.startup_recovery()

    post = await db.get_post(CHANNEL_ID, spotify_id=track.spotify_id)
    assert post is not None
    assert post.photo_message_id == 10
    assert post.audio_message_id == 11
    assert await db.scalar("SELECT COUNT(*) FROM posts") == 1
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
    assert await db.get_state(f"sending:{job.id}") is None
    assert await db.get_state(f"orphan_photo:{job.id}") is None
    assert (CHANNEL_ID, 10) not in fake_services.sender.deleted
    assert fake_services.sender.calls == ["send_photo", "send_audio"]
    assert await JobQueue(db).claim(CHANNEL_ID) is None


@pytest.mark.asyncio
async def test_keep_audio_tags_final_row_and_marks_moved_source_deleted(
    db: Database,
    settings: Settings,
    track: Track,
    tmp_path: Path,
    fake_services: Any,
) -> None:
    source_audio = write_mp3(tmp_path / "download.mp3", title="Old title")
    await db.upsert_file(
        AudioFile(
            path=source_audio,
            title="Old title",
            duration_s=1.04,
            codec="MP3",
            bitrate=128_000,
            size=source_audio.stat().st_size,
            source="ytdlp",
        )
    )
    fake_services.acquirer.path = source_audio
    job = await _scheduled_job(db, track, kind="steady")

    await fake_services.service.publish_job(job)

    old_row = await db.fetch_one("SELECT * FROM files WHERE path=?", (str(source_audio),))
    assert old_row is not None
    assert old_row["deleted_at"] is not None
    final_path = settings.inbox_dir / f"spotify_{track.spotify_id}.mp3"
    final_row = await db.fetch_one("SELECT * FROM files WHERE path=?", (str(final_path),))
    assert final_row is not None
    assert final_row["deleted_at"] is None
    assert final_row["title"] == track.title
    assert final_row["matched_spotify_id"] == track.spotify_id
    assert final_row["source"] == "local"


@pytest.mark.asyncio
async def test_manual_status_posted_even_if_last_publish_write_fails(
    db: Database,
    settings: Settings,
    fake_services: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_audio = write_mp3(settings.inbox_dir / "u1.mp3")
    await _record_ingest(db)
    job = await _manual_job(db, source_audio, spotify_id=None)
    original_set_state = db.set_state

    async def flaky_set_state(key: str, value: Any) -> None:
        if key == "last_publish":
            raise RuntimeError("db write failed")
        await original_set_state(key, value)

    monkeypatch.setattr(db, "set_state", flaky_set_state)

    post = await fake_services.service.publish_job(job)

    assert post.post_key == "file:u1"
    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "posted"
    )
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job.id,)) == "done"
