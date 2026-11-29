"""Safe publication pipeline: audio, card, photo + audio and the posts row."""

from __future__ import annotations

import logging
import shutil
import sqlite3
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
ORPHAN_KEY_PREFIX = "orphan_photo:"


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

        orphan_key = f"{ORPHAN_KEY_PREFIX}{job_id}"
        channel_id = job.channel_id
        try:
            existing = await self._find_existing_post(job)
            if existing is not None:
                logger.info(
                    "job %s is already published as %s; skipping send",
                    job_id,
                    existing.post_key,
                )
                await self._finish_duplicate(job, existing, orphan_key)
                return existing

            track = await self._resolve_track(job)
            audio_source = await self._resolve_audio(job, track)
            post_key = (
                f"spotify:{track.spotify_id}"
                if track.spotify_id
                else f"file:{job.file_unique_id}"
            )

            transcoded = Path(
                await ensure_playable_audio(
                    audio_source, max_mb=self.settings.upload_limit_mb
                )
            )
            audio_path = self._keep_audio(post_key, transcoded)
            if job.file_path is not None and Path(job.file_path) != audio_path:
                # A retry after a failure must not point at the moved source.
                await self.db.execute(
                    "UPDATE jobs SET file_path=?, updated_at=? WHERE id=?",
                    (str(audio_path), utcnow_iso(), job_id),
                )
            if audio_path != transcoded:
                await self._mark_file_deleted(transcoded)

            # Tag first: the final files row and card must see the post tags.
            tag_audio(audio_path, track)
            final_file = analyze_file(audio_path)
            if self.settings.keep_audio:
                await self.db.upsert_file(
                    replace(
                        final_file,
                        matched_spotify_id=track.spotify_id or None,
                        source="local",
                    )
                )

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
            stored = await self._complete_job(job_id, post, orphan_key)
            await self._after_publish(
                job, stored, audio_path, final_file, track, link.url
            )
            return stored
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
            try:
                await self.sender.notify_owner(f"❌ Ошибка публикации: {exc}")
            except Exception:
                logger.warning("could not notify owner", exc_info=True)
            raise

    async def _find_existing_post(self, job: Job) -> Post | None:
        if not job.spotify_id and not job.file_unique_id:
            return None
        return await self.db.get_post(
            job.channel_id,
            spotify_id=job.spotify_id or None,
            file_unique_id=job.file_unique_id,
        )

    async def _finish_duplicate(
        self, job: Job, post: Post, orphan_key: str
    ) -> None:
        await self._mark_job_done(job.id, orphan_key)
        await self._set_manual_status(job, "posted")
        url = ""
        try:
            if post.photo_message_id is not None:
                url = await self.sender.post_url(
                    post.channel_id, post.photo_message_id
                )
        except Exception:
            logger.warning("could not build a duplicate post link", exc_info=True)
        try:
            await self.sender.notify_owner(f"✅ Уже опубликовано\n{url}".rstrip())
        except Exception:
            logger.warning("could not notify owner", exc_info=True)

    async def _complete_job(
        self, job_id: int, post: Post, orphan_key: str
    ) -> Post:
        try:
            async with self.db.transaction():
                await self.queue.complete(job_id, post)
                # Same transaction: a crash cannot leave a stale orphan key
                # that cleanup would mistake for a partial post.
                await self.db.execute(
                    "DELETE FROM runtime_state WHERE key=?", (orphan_key,)
                )
            return post
        except sqlite3.IntegrityError:
            # A concurrent writer inserted the same post first. The photo and
            # audio are live; treat this as already published, not a failure.
            logger.warning(
                "post %s already existed while completing job %s",
                post.post_key,
                job_id,
            )
            await self._mark_job_done(job_id, orphan_key)
            existing = await self.db.get_post(
                post.channel_id,
                spotify_id=post.spotify_id,
                file_unique_id=post.file_unique_id,
            )
            return existing or post

    async def _mark_job_done(self, job_id: int | None, orphan_key: str) -> None:
        if job_id is None:
            return
        async with self.db.transaction():
            await self.db.execute(
                "UPDATE jobs SET status='done', last_error=NULL, "
                "available_at=NULL, updated_at=? WHERE id=?",
                (utcnow_iso(), job_id),
            )
            await self.db.execute(
                "DELETE FROM runtime_state WHERE key=?", (orphan_key,)
            )

    async def _after_publish(
        self,
        job: Job,
        post: Post,
        audio_path: Path,
        final_file: AudioFile,
        track: Track,
        url: str,
    ) -> None:
        """Best-effort bookkeeping after the post is already recorded."""
        try:
            await self.db.set_state("last_publish", post.posted_at)
        except Exception:
            logger.warning("could not record last_publish", exc_info=True)
        await self._set_manual_status(job, "posted")
        if not self.settings.keep_audio:
            try:
                await self._finalize_transient_audio(
                    audio_path, final_file, track
                )
            except Exception:
                logger.warning(
                    "could not finalize transient audio %s",
                    audio_path,
                    exc_info=True,
                )
        try:
            await self.sender.notify_owner(
                f"✅ Готово: {track.artist} — {track.title}\n{url}"
            )
        except Exception:
            logger.warning("could not notify owner", exc_info=True)

    async def _finalize_transient_audio(
        self, audio_path: Path, final_file: AudioFile, track: Track
    ) -> None:
        """Record historical coverage and remove audio when KEEP_AUDIO=false."""
        await self.db.upsert_file(
            replace(
                final_file,
                matched_spotify_id=track.spotify_id or None,
                source="local",
                deleted_at=utcnow_iso(),
            )
        )
        audio_path.unlink(missing_ok=True)

    async def _mark_file_deleted(self, path: Path) -> None:
        exists = await self.db.scalar(
            "SELECT 1 FROM files WHERE path=?", (str(path),)
        )
        if not exists:
            return
        await self.db.execute(
            "UPDATE files SET deleted_at=? WHERE path=?",
            (utcnow_iso(), str(path)),
        )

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
            channel_id = int(channel_value)
            message_id = int(message_value)
        except ValueError:
            logger.warning("malformed orphan photo state %s=%s", orphan_key, raw)
            await self.db.execute(
                "DELETE FROM runtime_state WHERE key=?", (orphan_key,)
            )
            return
        try:
            deleted = await self.sender.delete_message(channel_id, message_id)
        except Exception:
            logger.warning(
                "could not delete orphan photo from state %s=%s",
                orphan_key,
                raw,
                exc_info=True,
            )
            return
        if deleted is False:
            logger.warning(
                "Telegram refused to delete orphan photo %s in %s; keeping state",
                message_id,
                channel_id,
            )
            try:
                await self.sender.notify_owner(
                    f"Не удалось удалить фото {message_id} в канале "
                    f"{channel_id}; удалите его вручную."
                )
            except Exception:
                logger.warning("could not notify owner", exc_info=True)
            return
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
