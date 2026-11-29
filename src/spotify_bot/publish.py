"""Safe publication pipeline: audio, card, photo + audio and the posts row."""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

from .audio.analyze import analyze_file
from .audio.service import AudioAcquirer
from .audio.transcode import ensure_playable_audio, quality_label, tag_audio
from .card.cover import fetch_cover
from .card.layout import CardData
from .config import Settings
from .db import Database
from .models import AudioFile, Job, JobStatus, Post, Track, TrackSource, utcnow_iso
from .queue import JobQueue
from .spotify.matcher import MAX_DURATION_DIFF_S, duration_diff_s
from .telegram.sender import TelegramSender

logger = logging.getLogger(__name__)

Renderer = Callable[[CardData, Path, Path], Path]

MANUAL_SOURCE_NAME = "Из канала"


class PublishError(RuntimeError):
    """A publication step failed and the job must not be marked done."""

    def __init__(self, message: str, *, status: JobStatus = "failed") -> None:
        super().__init__(message)
        self.status = status


def track_from_file(file: AudioFile) -> Track:
    """Build a manual, non-Spotify track from file tags.

    The empty ``spotify_id`` is what makes the post key and caption fall back
    to the file identity / «без Spotify» path.
    """
    duration_ms = (
        round(file.duration_s * 1000)
        if file.duration_s is not None
        else None
    )
    return Track(
        spotify_id="",
        isrc=file.isrc,
        title=file.title or file.path.stem,
        artist=file.artist or "Неизвестный исполнитель",
        album=None,
        duration_ms=duration_ms,
        spotify_url=None,
    )


def _track_from_row(row: dict[str, Any]) -> Track:
    return Track(
        spotify_id=str(row["spotify_id"]),
        isrc=row["isrc"],
        title=row["title"],
        artist=row["artist"],
        album=row["album"],
        year=row["year"],
        duration_ms=row["duration_ms"],
        explicit=bool(row["explicit"]),
        cover_url=row["cover_url"],
        spotify_url=row["spotify_url"],
        track_number=row["track_number"],
        disc_number=row["disc_number"],
        album_type=row["album_type"],
        total_tracks=row["total_tracks"],
        added_at=row["added_at"],
        primary_source_id=row["primary_source_id"],
    )


def _source_icon(source: TrackSource | None) -> str:
    if source is None or source.collection_type == "manual":
        return "download"
    if source.collection_type == "liked":
        return "favorite"
    return "queue_music"


class PublishService:
    """Prepare one job and publish it atomically from the channel's view."""

    def __init__(
        self,
        db: Database,
        acquirer: AudioAcquirer,
        renderer: Renderer,
        sender: TelegramSender,
        settings: Settings,
        http: httpx.AsyncClient,
        queue: JobQueue | None = None,
    ) -> None:
        self.db = db
        self.acquirer = acquirer
        self.renderer = renderer
        self.sender = sender
        self.settings = settings
        self.http = http
        self.queue = queue if queue is not None else JobQueue(db)

    @staticmethod
    def track_from_file(file: AudioFile) -> Track:
        """Class-level alias for the module helper."""
        return track_from_file(file)

    async def publish_job(self, job: Job) -> Post:
        """Publish one claimed job, recording the post only after audio succeeds."""
        job_id = job.id
        if job_id is None:
            raise PublishError("cannot publish a job without an id")

        orphan_key = f"orphan_photo:{job_id}"
        channel_id = job.channel_id
        try:
            track = await self._resolve_track(job)
            audio_source = await self._resolve_audio(job, track)
            post_key = (
                f"spotify:{track.spotify_id}"
                if track.spotify_id
                else f"file:{job.file_unique_id}"
            )

            transcoded = await ensure_playable_audio(
                audio_source, max_mb=self.settings.upload_limit_mb
            )
            audio_path = self._keep_audio(post_key, Path(transcoded))
            final_file = analyze_file(audio_path)
            if self.settings.keep_audio:
                await self.db.upsert_file(
                    replace(
                        final_file,
                        matched_spotify_id=track.spotify_id or None,
                        source="local",
                    )
                )
            tag_audio(audio_path, track)

            source = (
                await self.db.get_primary_source(track.spotify_id)
                if track.spotify_id
                else None
            )
            post_position = (
                source.position
                if source is not None and source.position
                else await self.db.count_posts(channel_id) + 1
            )
            source_name = (
                source.collection_name
                if source is not None and source.collection_name
                else MANUAL_SOURCE_NAME
            )
            cover = await fetch_cover(
                track, self.http, self.settings.state_dir / "cache" / "covers"
            )
            card_data = CardData(
                title=track.title,
                artist=track.artist,
                album=track.album,
                year=track.year,
                duration_s=(
                    track.duration_ms // 1000
                    if track.duration_ms is not None
                    else None
                ),
                explicit=track.explicit,
                cover_path=cover,
                source_icon=_source_icon(source),
                source_name=source_name,
                track_position=post_position,
                track_number=track.track_number,
                total_tracks=track.total_tracks,
                disc_number=track.disc_number,
                album_type=track.album_type,
                quality_label=quality_label(final_file),
            )
            card_path = (
                self.settings.state_dir
                / "cards"
                / f"{post_key.replace(':', '_')}.png"
            )
            card_path = Path(
                self.renderer(card_data, self.settings.fonts_dir, card_path)
            )

            async def mark_orphan(message_id: int) -> None:
                await self.db.set_state(
                    orphan_key, f"{channel_id}:{message_id}"
                )

            link = await self.sender.send_post(
                channel_id,
                card_path,
                audio_path,
                cover,
                track,
                raw_chat_id=job.raw_chat_id,
                raw_message_id=job.raw_message_id,
                on_photo_sent=mark_orphan,
            )
            post = Post(
                channel_id=channel_id,
                post_key=post_key,
                spotify_id=track.spotify_id or None,
                file_unique_id=job.file_unique_id,
                card_path=card_path,
                photo_message_id=link.photo_message_id,
                audio_message_id=link.audio_message_id,
                posted_at=utcnow_iso(),
            )
            await self.queue.complete(job_id, post)
            # The post is already published and recorded; a bookkeeping
            # failure must not send the job (and the photo) into the error path.
            try:
                await self.db.execute(
                    "DELETE FROM runtime_state WHERE key=?", (orphan_key,)
                )
                await self.db.set_state("last_publish", post.posted_at)
                await self._set_manual_status(job, "posted")
            except Exception:
                logger.warning(
                    "post %s completed but its bookkeeping failed",
                    post.post_key,
                    exc_info=True,
                )
            await self.sender.notify_owner(
                f"✅ Готово: {track.artist} — {track.title}\n{link.url}"
            )
            return post
        except Exception as exc:
            logger.exception("publish job %s failed", job_id)
            try:
                await self._delete_orphan(orphan_key)
            except Exception:
                logger.warning(
                    "could not clear orphan state for job %s",
                    job_id,
                    exc_info=True,
                )
            status: JobStatus = (
                exc.status if isinstance(exc, PublishError) else "failed"
            )
            try:
                await self.queue.fail(job_id, str(exc), status=status)
            except Exception:
                logger.warning(
                    "could not mark job %s as failed", job_id, exc_info=True
                )
            await self._set_manual_status(job, "failed")
            await self.sender.notify_owner(f"❌ Ошибка публикации: {exc}")
            raise

    async def _resolve_track(self, job: Job) -> Track:
        if job.spotify_id:
            row = await self.db.fetch_one(
                "SELECT * FROM tracks WHERE spotify_id=?", (job.spotify_id,)
            )
            if row is not None:
                return _track_from_row(row)

        if job.file_path is not None:
            return track_from_file(analyze_file(job.file_path))

        raise PublishError(
            f"job {job.id} has neither a Spotify track nor a file"
        )

    async def _resolve_audio(self, job: Job, track: Track) -> Path:
        if job.file_path is not None:
            path = Path(job.file_path)
            if not path.is_file():
                raise PublishError(f"job file does not exist: {path}")
            file = analyze_file(path)
            if track.spotify_id:
                diff = duration_diff_s(track, file)
                if diff is not None and diff > MAX_DURATION_DIFF_S:
                    raise PublishError(
                        "audio duration is "
                        f"{diff:.1f}s off from Spotify (max {MAX_DURATION_DIFF_S:.0f}s)"
                    )
            return path

        acquired = await self.acquirer.acquire(track)
        if acquired is None:
            raise PublishError(
                f"no verified audio found for track {track.spotify_id or track.title}",
                status="missing",
            )
        path = Path(acquired.path)
        if not path.is_file():
            raise PublishError(f"acquired audio disappeared: {path}")
        return path

    def _keep_audio(self, post_key: str, transcoded: Path) -> Path:
        if not self.settings.keep_audio:
            return transcoded

        target = self.settings.inbox_dir / (
            f"{post_key.replace(':', '_')}{transcoded.suffix}"
        )
        self.settings.inbox_dir.mkdir(parents=True, exist_ok=True)
        if transcoded.resolve() != target.resolve():
            if target.exists():
                target.unlink()
            shutil.move(str(transcoded), str(target))
        return target

    async def _delete_orphan(self, orphan_key: str) -> None:
        raw = await self.db.get_state(orphan_key)
        if raw is None:
            return
        try:
            channel_value, message_value = str(raw).split(":", 1)
            await self.sender.delete_message(
                int(channel_value), int(message_value)
            )
        except Exception:
            logger.warning(
                "could not delete orphan photo from state %s=%s",
                orphan_key,
                raw,
                exc_info=True,
            )
        finally:
            await self.db.execute(
                "DELETE FROM runtime_state WHERE key=?", (orphan_key,)
            )

    async def _set_manual_status(self, job: Job, status: str) -> None:
        if job.raw_message_id is None:
            return
        ingest_key = f"{job.channel_id}:{job.raw_message_id}"
        try:
            await self.db.execute(
                "UPDATE manual_ingest SET status=? WHERE ingest_key=?",
                (status, ingest_key),
            )
        except Exception:
            logger.warning(
                "could not set manual_ingest %s to %s",
                ingest_key,
                status,
                exc_info=True,
            )
