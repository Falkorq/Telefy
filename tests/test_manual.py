"""Manual channel drops: link parsing, download limits, dedup and enqueueing."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mutagen.id3 import ID3, TIT2, TPE1, TSRC

from spotify_bot.audio.analyze import analyze_file
from spotify_bot.config import Settings
from spotify_bot.db import Database
from spotify_bot.models import Post, Track, utcnow_iso
from spotify_bot.queue import JobQueue
from spotify_bot.telegram.download import (
    FileAccessError,
    FileTooLarge,
    TelegramFileDownloader,
)
from spotify_bot.telegram.manual import (
    IngestRequest,
    ManualIngest,
    extract_spotify_track_id,
)

# A valid MPEG-1 Layer III frame header (128 kbps, 44.1 kHz) plus padding.
_MP3_FRAME = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\x00" * 413
TRACK_ID = "sp-track-1"
CHANNEL_ID = 200


def _write_mp3(
    path: Path,
    *,
    title: str = "The Less I Know the Better",
    artist: str = "Tame Impala",
    isrc: str = "USQE91500001",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_MP3_FRAME * 40)
    id3 = ID3()
    id3.add(TIT2(encoding=3, text=title))
    id3.add(TPE1(encoding=3, text=artist))
    id3.add(TSRC(encoding=3, text=isrc))
    id3.save(path)
    return path


class FakeSpotify:
    """Spotify client double with recorded get/search calls."""

    def __init__(self, track: Track) -> None:
        self.track = track
        self.search_result: Track | None = track
        self.get_calls: list[str] = []
        self.search_calls: list[tuple[str | None, str, str, int | None]] = []
        self.get_error: Exception | None = None
        self.search_error: Exception | None = None

    async def get_track(self, spotify_id: str) -> Track:
        self.get_calls.append(spotify_id)
        if self.get_error is not None:
            raise self.get_error
        return replace(self.track, spotify_id=spotify_id)

    async def search_track(
        self,
        isrc: str | None,
        title: str,
        artist: str,
        duration_ms: int | None = None,
    ) -> Track | None:
        self.search_calls.append((isrc, title, artist, duration_ms))
        if self.search_error is not None:
            raise self.search_error
        return self.search_result


class FakeDownloader:
    """Downloader double that writes a real tagged MP3 on demand."""

    def __init__(self, target: Path) -> None:
        self.target = target
        self.calls: list[tuple[str, str, str | None]] = []
        self.error: Exception | None = None

    async def download(
        self, file_id: str, file_unique_id: str, file_name: str | None = None
    ) -> Path:
        self.calls.append((file_id, file_unique_id, file_name))
        if self.error is not None:
            raise self.error
        return _write_mp3(self.target)


@pytest.fixture
def fake_spotify(track: Track) -> FakeSpotify:
    return FakeSpotify(track)


@pytest.fixture
def downloader(settings: Settings) -> FakeDownloader:
    return FakeDownloader(settings.inbox_dir / "downloaded.mp3")


@pytest.fixture
def manual(
    db: Database,
    settings: Settings,
    fake_spotify: FakeSpotify,
    downloader: FakeDownloader,
    fake_sender: Any,
) -> ManualIngest:
    return ManualIngest(
        db,
        settings,
        fake_spotify,
        downloader,
        JobQueue(db),
        fake_sender,
    )


def link_request(**overrides: Any) -> IngestRequest:
    values: dict[str, Any] = {
        "channel_id": CHANNEL_ID,
        "message_id": 7,
        "update_id": 1,
        "text": f"https://open.spotify.com/track/{TRACK_ID}?si=abc",
    }
    values.update(overrides)
    return IngestRequest(**values)


def file_request(**overrides: Any) -> IngestRequest:
    values: dict[str, Any] = {
        "channel_id": CHANNEL_ID,
        "message_id": 8,
        "update_id": 2,
        "text": None,
        "audio_file_id": "audio-file-id",
        "file_unique_id": "unique-file-1",
        "mime_type": "audio/mpeg",
        "file_name": "track.mp3",
    }
    values.update(overrides)
    return IngestRequest(**values)


def test_extract_spotify_track_id() -> None:
    assert (
        extract_spotify_track_id("https://open.spotify.com/track/abc?si=1") == "abc"
    )
    assert extract_spotify_track_id("spotify:track:abc") == "abc"
    assert extract_spotify_track_id("no link") is None
    assert extract_spotify_track_id(None) is None
    assert extract_spotify_track_id("") is None


def test_extract_spotify_track_id_from_text_and_locale_path() -> None:
    assert (
        extract_spotify_track_id(
            "слушай https://open.spotify.com/intl-de/track/XYZ123?si=x потом"
        )
        == "XYZ123"
    )
    assert extract_spotify_track_id("track: no scheme") is None


@pytest.mark.asyncio
async def test_link_uses_cached_track_when_spotify_is_unavailable(
    db: Database, manual: ManualIngest, fake_spotify: FakeSpotify, track: Track
) -> None:
    await db.upsert_track(track)
    fake_spotify.get_error = RuntimeError("spotify offline")

    outcome = await manual.handle(link_request())

    assert outcome.status == "queued"
    assert outcome.spotify_id == TRACK_ID
    assert await db.get_track(TRACK_ID) is not None


async def test_link_without_cached_track_still_fails_when_spotify_is_down(
    db: Database, manual: ManualIngest, fake_spotify: FakeSpotify
) -> None:
    fake_spotify.get_error = RuntimeError("spotify offline")

    outcome = await manual.handle(link_request())

    assert outcome.status == "failed"
    assert "spotify offline" in (outcome.message or "")


async def test_link_queues_manual_job(
    db: Database,
    manual: ManualIngest,
    fake_spotify: FakeSpotify,
    downloader: FakeDownloader,
    fake_sender: Any,
) -> None:
    out = await manual.handle(link_request())

    assert out.status == "queued"
    assert out.spotify_id == TRACK_ID
    assert fake_spotify.get_calls == [TRACK_ID]
    assert downloader.calls == []
    assert fake_sender.dm_text == ""
    assert await db.get_state("manual:200:7") is None
    assert (
        await db.scalar(
            "SELECT COUNT(*) FROM manual_ingest WHERE ingest_key='200:7'"
        )
        == 1
    )
    ingest = await db.fetch_one("SELECT * FROM manual_ingest WHERE ingest_key='200:7'")
    assert ingest is not None
    assert ingest["status"] == "queued"
    assert ingest["spotify_id"] == TRACK_ID
    assert ingest["update_id"] == 1
    assert ingest["raw_chat_id"] == CHANNEL_ID
    assert ingest["raw_message_id"] == 7
    assert await db.scalar("SELECT COUNT(*) FROM tracks WHERE spotify_id=?", (TRACK_ID,)) == 1
    job = await db.fetch_one("SELECT * FROM jobs")
    assert job is not None
    assert job["kind"] == "manual"
    assert job["priority"] == 100
    assert job["status"] == "pending"
    assert job["spotify_id"] == TRACK_ID
    assert job["file_path"] is None
    assert job["file_unique_id"] is None
    assert job["raw_chat_id"] == CHANNEL_ID
    assert job["raw_message_id"] == 7


@pytest.mark.asyncio
async def test_replay_is_ignored(
    db: Database, manual: ManualIngest, fake_spotify: FakeSpotify
) -> None:
    first = await manual.handle(link_request())
    second = await manual.handle(link_request())

    assert first.status == "queued"
    assert second.status == "ignored"
    assert fake_spotify.get_calls == [TRACK_ID]
    assert await db.scalar("SELECT COUNT(*) FROM manual_ingest") == 1
    assert await db.scalar("SELECT COUNT(*) FROM jobs") == 1
    ingest = await db.fetch_one("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
    assert ingest == {"status": "queued"}


@pytest.mark.asyncio
async def test_same_message_id_in_another_channel_is_not_replay(
    db: Database, manual: ManualIngest, fake_spotify: FakeSpotify
) -> None:
    await manual.handle(link_request())
    out = await manual.handle(link_request(channel_id=300))

    assert out.status == "queued"
    assert await db.scalar("SELECT COUNT(*) FROM manual_ingest") == 2
    assert await db.scalar("SELECT COUNT(*) FROM jobs") == 2
    assert fake_spotify.get_calls == [TRACK_ID, TRACK_ID]


@pytest.mark.asyncio
async def test_second_drop_of_unpublished_track_keeps_original_job(
    db: Database,
    manual: ManualIngest,
    fake_spotify: FakeSpotify,
    fake_sender: Any,
) -> None:
    first = await manual.handle(link_request())
    original = await db.fetch_one("SELECT id, raw_message_id, status FROM jobs")

    second = await manual.handle(link_request(message_id=11, update_id=2))

    assert first.status == "queued"
    assert second.status == "duplicate"
    assert second.spotify_id == TRACK_ID
    assert second.message is not None and "очеред" in second.message.lower()
    assert fake_sender.deleted == [(CHANNEL_ID, 11)]
    assert "в очереди" in fake_sender.dm_text.lower()
    assert f"https://t.me/c/{CHANNEL_ID}/7" in fake_sender.dm_text
    assert fake_spotify.get_calls == [TRACK_ID, TRACK_ID]

    jobs = await db.fetch_all("SELECT * FROM jobs")
    assert len(jobs) == 1
    job = jobs[0]
    assert original is not None
    assert job["id"] == original["id"]
    assert job["kind"] == "manual"
    assert job["status"] == "pending"
    assert job["raw_chat_id"] == CHANNEL_ID
    assert job["raw_message_id"] == 7
    assert (
        await db.scalar(
            "SELECT status FROM manual_ingest WHERE ingest_key='200:7'"
        )
        == "queued"
    )
    assert (
        await db.scalar(
            "SELECT status FROM manual_ingest WHERE ingest_key='200:11'"
        )
        == "duplicate"
    )


@pytest.mark.asyncio
async def test_duplicate_by_spotify_id_deletes_raw_and_dms(
    db: Database, manual: ManualIngest, fake_sender: Any
) -> None:
    await db.insert_post(
        Post(
            channel_id=CHANNEL_ID,
            post_key=f"spotify:{TRACK_ID}",
            spotify_id=TRACK_ID,
            photo_message_id=42,
            posted_at=utcnow_iso(),
        )
    )

    out = await manual.handle(link_request())

    assert out.status == "duplicate"
    assert out.spotify_id == TRACK_ID
    assert fake_sender.deleted == [(CHANNEL_ID, 7)]
    assert "уже было" in fake_sender.dm_text.lower()
    assert "https://t.me/c/200/42" in fake_sender.dm_text
    assert await db.scalar("SELECT COUNT(*) FROM jobs") == 0
    ingest = await db.fetch_one("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
    assert ingest == {"status": "duplicate"}


@pytest.mark.asyncio
async def test_duplicate_by_file_unique_id_keeps_no_spotify_path(
    db: Database,
    manual: ManualIngest,
    fake_spotify: FakeSpotify,
    downloader: FakeDownloader,
    fake_sender: Any,
) -> None:
    fake_spotify.search_result = None
    await db.insert_post(
        Post(
            channel_id=CHANNEL_ID,
            post_key="file:unique-file-1",
            file_unique_id="unique-file-1",
            photo_message_id=43,
            posted_at=utcnow_iso(),
        )
    )

    out = await manual.handle(file_request())

    assert out.status == "duplicate"
    assert out.spotify_id is None
    assert downloader.calls == [("audio-file-id", "unique-file-1", "track.mp3")]
    assert fake_sender.deleted == [(CHANNEL_ID, 8)]
    assert "https://t.me/c/200/43" in fake_sender.dm_text
    assert await db.scalar("SELECT COUNT(*) FROM jobs") == 0
    ingest = await db.fetch_one("SELECT status FROM manual_ingest WHERE ingest_key='200:8'")
    assert ingest == {"status": "duplicate"}


@pytest.mark.asyncio
async def test_file_only_match_queues_spotify_track(
    db: Database,
    manual: ManualIngest,
    fake_spotify: FakeSpotify,
    downloader: FakeDownloader,
) -> None:
    out = await manual.handle(file_request())

    assert out.status == "queued"
    assert out.spotify_id == TRACK_ID
    assert downloader.calls == [("audio-file-id", "unique-file-1", "track.mp3")]
    analysed = analyze_file(downloader.target)
    assert analysed.duration_s is not None
    expected_duration = int(analysed.duration_s * 1000)
    isrc, title, artist, duration_ms = fake_spotify.search_calls[0]
    assert isrc == "USQE91500001"
    assert title == "The Less I Know the Better"
    assert artist == "Tame Impala"
    assert duration_ms == pytest.approx(expected_duration, abs=5)
    assert await db.scalar("SELECT COUNT(*) FROM tracks WHERE spotify_id=?", (TRACK_ID,)) == 1
    job = await db.fetch_one("SELECT * FROM jobs")
    assert job is not None
    assert job["kind"] == "manual"
    assert job["spotify_id"] == TRACK_ID
    assert job["file_path"] == str(downloader.target)
    assert job["file_unique_id"] == "unique-file-1"
    ingest = await db.fetch_one("SELECT status FROM manual_ingest WHERE ingest_key='200:8'")
    assert ingest == {"status": "queued"}


@pytest.mark.asyncio
async def test_file_only_without_match_queues_without_spotify(
    db: Database,
    manual: ManualIngest,
    fake_spotify: FakeSpotify,
    downloader: FakeDownloader,
) -> None:
    fake_spotify.search_result = None

    out = await manual.handle(file_request())

    assert out.status == "queued"
    assert out.spotify_id is None
    assert out.message is not None and "без Spotify" in out.message
    job = await db.fetch_one("SELECT * FROM jobs")
    assert job is not None
    assert job["kind"] == "manual"
    assert job["spotify_id"] is None
    assert job["file_path"] == str(downloader.target)
    assert job["file_unique_id"] == "unique-file-1"
    assert await db.scalar("SELECT COUNT(*) FROM tracks") == 0
    ingest = await db.fetch_one("SELECT status FROM manual_ingest WHERE ingest_key='200:8'")
    assert ingest == {"status": "queued"}


@pytest.mark.asyncio
async def test_file_and_link_uses_link_metadata_and_file_audio(
    db: Database,
    manual: ManualIngest,
    fake_spotify: FakeSpotify,
    downloader: FakeDownloader,
) -> None:
    req = file_request(
        text=f"spotify:track:{TRACK_ID}",
        document_file_id="document-file-id",
        audio_file_id=None,
        file_unique_id="unique-file-2",
        mime_type="audio/flac",
        file_name="drop.flac",
    )

    out = await manual.handle(req)

    assert out.status == "queued"
    assert out.spotify_id == TRACK_ID
    assert fake_spotify.get_calls == [TRACK_ID]
    assert fake_spotify.search_calls == []
    assert downloader.calls == [("document-file-id", "unique-file-2", "drop.flac")]
    job = await db.fetch_one("SELECT * FROM jobs")
    assert job is not None
    assert job["spotify_id"] == TRACK_ID
    assert job["file_path"] == str(downloader.target)
    assert job["file_unique_id"] == "unique-file-2"


@pytest.mark.asyncio
async def test_file_too_large_fails_keeps_raw_and_dms(
    db: Database,
    manual: ManualIngest,
    downloader: FakeDownloader,
    fake_sender: Any,
) -> None:
    downloader.error = FileTooLarge(
        "файл слишком большой: 99.0 МБ (лимит 20 МБ)"
    )

    out = await manual.handle(file_request())

    assert out.status == "failed"
    assert fake_sender.deleted == []
    assert "слишком" in fake_sender.dm_text.lower()
    assert "Публикация отменена" in fake_sender.dm_text
    assert fake_sender.dm_text.lower().count("слишком") == 1
    assert await db.scalar("SELECT COUNT(*) FROM jobs") == 0
    ingest = await db.fetch_one("SELECT status FROM manual_ingest WHERE ingest_key='200:8'")
    assert ingest == {"status": "failed"}


@pytest.mark.asyncio
async def test_spotify_error_fails_keeps_raw_and_dms(
    db: Database,
    manual: ManualIngest,
    fake_spotify: FakeSpotify,
    fake_sender: Any,
) -> None:
    fake_spotify.get_error = RuntimeError("spotify is down")

    out = await manual.handle(link_request())

    assert out.status == "failed"
    assert fake_sender.deleted == []
    assert "spotify is down" in fake_sender.dm_text
    assert await db.scalar("SELECT COUNT(*) FROM jobs") == 0
    ingest = await db.fetch_one("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
    assert ingest == {"status": "failed"}


@pytest.mark.asyncio
async def test_no_link_and_no_file_is_ignored_without_ingest_row(
    db: Database, manual: ManualIngest, fake_sender: Any
) -> None:
    out = await manual.handle(
        IngestRequest(channel_id=CHANNEL_ID, message_id=9, update_id=3, text="hello")
    )

    assert out.status == "ignored"
    assert fake_sender.dm_text == ""
    assert await db.scalar("SELECT COUNT(*) FROM manual_ingest") == 0
    assert await db.scalar("SELECT COUNT(*) FROM jobs") == 0


@pytest.mark.asyncio
async def test_manual_promotes_colliding_scheduled_job(
    db: Database, manual: ManualIngest, track: Track
) -> None:
    await db.upsert_track(track)
    await db.enqueue_job(
        channel_id=CHANNEL_ID,
        spotify_id=TRACK_ID,
        kind="backfill",
        order_key=1,
    )

    out = await manual.handle(link_request())

    assert out.status == "queued"
    assert await db.scalar("SELECT COUNT(*) FROM jobs") == 1
    job = await db.fetch_one("SELECT * FROM jobs")
    assert job is not None
    assert job["kind"] == "manual"
    assert job["priority"] == 100
    assert job["spotify_id"] == TRACK_ID
    assert job["raw_chat_id"] == CHANNEL_ID
    assert job["raw_message_id"] == 7


@pytest.mark.asyncio
async def test_local_api_copy_uses_absolute_path_and_file_name_suffix(
    settings: Settings, fake_bot: Any, tmp_path: Path
) -> None:
    source = tmp_path / "telegram-bot-api" / "file_1.flac"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"flac bytes")
    fake_bot.files["file-id"] = SimpleNamespace(
        file_path=str(source), file_size=source.stat().st_size
    )
    downloader = TelegramFileDownloader(fake_bot, settings)

    destination = await downloader.download("file-id", "uniq-1", "song.flac")

    assert destination == settings.inbox_dir / "uniq-1.flac"
    assert destination.read_bytes() == b"flac bytes"


@pytest.mark.asyncio
async def test_local_api_unreadable_file_reports_actionable_error(
    settings: Settings, fake_bot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "telegram-bot-api" / "file_1.mp3"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"mp3 bytes")
    fake_bot.files["file-id"] = SimpleNamespace(
        file_path=str(source), file_size=source.stat().st_size
    )
    downloader = TelegramFileDownloader(fake_bot, settings)

    async def denied(source: Path, destination: Path) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(downloader, "_copy", denied)

    with pytest.raises(FileAccessError, match="group_add"):
        await downloader.download("file-id", "uniq-denied", "song.mp3")

    assert not (settings.inbox_dir / "uniq-denied.mp3").exists()


@pytest.mark.asyncio
async def test_local_api_suffix_falls_back_to_remote_path(
    settings: Settings, fake_bot: Any, tmp_path: Path
) -> None:
    source = tmp_path / "telegram-bot-api" / "file_2.MP3"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"mp3 bytes")
    fake_bot.files["file-id"] = SimpleNamespace(
        file_path=str(source), file_size=source.stat().st_size
    )
    downloader = TelegramFileDownloader(fake_bot, settings)

    destination = await downloader.download("file-id", "uniq-2", None)

    assert destination == settings.inbox_dir / "uniq-2.mp3"


@pytest.mark.asyncio
async def test_local_api_oversize_raises_and_writes_nothing(
    settings: Settings, fake_bot: Any, tmp_path: Path
) -> None:
    settings.max_upload_mb = 0
    source = tmp_path / "telegram-bot-api" / "file_3.mp3"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"x")
    fake_bot.files["file-id"] = SimpleNamespace(
        file_path=str(source), file_size=source.stat().st_size
    )
    downloader = TelegramFileDownloader(fake_bot, settings)

    with pytest.raises(FileTooLarge, match="слишком"):
        await downloader.download("file-id", "uniq-3", "song.mp3")

    assert not (settings.inbox_dir / "uniq-3.mp3").exists()


@pytest.mark.asyncio
async def test_public_api_declared_size_over_limit_fails_before_download(
    settings: Settings, fake_bot: Any
) -> None:
    settings.use_local_bot_api = False
    fake_bot.files["file-id"] = SimpleNamespace(
        file_path="music/file_4.mp3", file_size=21 * 1024 * 1024
    )
    downloader = TelegramFileDownloader(fake_bot, settings)

    with pytest.raises(FileTooLarge, match="слишком"):
        await downloader.download("file-id", "uniq-4", "song.mp3")

    assert not (settings.inbox_dir / "uniq-4.mp3").exists()


@pytest.mark.asyncio
async def test_public_api_downloads_and_defaults_to_bin(
    settings: Settings, fake_bot: Any
) -> None:
    settings.use_local_bot_api = False
    fake_bot.files["file-id"] = SimpleNamespace(
        file_path="music/file_5", file_size=5
    )
    downloads: list[tuple[str, Path]] = []

    async def download_file(file_path: str, destination: Any) -> None:
        target = Path(destination)
        downloads.append((file_path, target))
        target.write_bytes(b"audio")

    fake_bot.download_file = download_file  # type: ignore[method-assign]
    downloader = TelegramFileDownloader(fake_bot, settings)

    destination = await downloader.download("file-id", "uniq-5", None)

    assert downloads == [("music/file_5", settings.inbox_dir / "uniq-5.bin")]
    assert destination == settings.inbox_dir / "uniq-5.bin"
    assert destination.read_bytes() == b"audio"


@pytest.mark.asyncio
async def test_public_api_missing_local_path_falls_back_to_download(
    settings: Settings, fake_bot: Any, tmp_path: Path
) -> None:
    settings.max_upload_mb = 0
    fake_bot.files["file-id"] = SimpleNamespace(
        file_path=str(tmp_path / "absent.mp3"), file_size=None
    )

    async def download_file(file_path: str, destination: Any) -> None:
        Path(destination).write_bytes(b"x")

    fake_bot.download_file = download_file  # type: ignore[method-assign]
    downloader = TelegramFileDownloader(fake_bot, settings)

    with pytest.raises(FileTooLarge, match="слишком"):
        await downloader.download("file-id", "uniq-6", "song.mp3")

    assert not (settings.inbox_dir / "uniq-6.mp3").exists()
