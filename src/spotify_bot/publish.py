"""Safe publication pipeline: audio, card, photo + audio and the posts row."""

from __future__ import annotations

import json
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
from .card.cover import extract_embedded_cover, fetch_cover
from .card.layout import CardData
from .config import Settings
from .db import Database
from .models import AudioFile, Job, JobStatus, Post, Track, TrackSource, utcnow_iso
from .pause import PauseGate, PublishPaused
from .queue import JobQueue
from .spotify.matcher import MAX_DURATION_DIFF_S, duration_diff_s
from .telegram.sender import TelegramSender

logger = logging.getLogger(__name__)

Renderer = Callable[[CardData, Path, Path], Path]

MANUAL_SOURCE_NAME = "Из канала"
ORPHAN_KEY_PREFIX = "orphan_photo:"
SENDING_KEY_PREFIX = "sending:"


def sending_key(job_id: int) -> str:
    """Durable state key for a job whose photo or audio is already live."""
    return f"{SENDING_KEY_PREFIX}{job_id}"


def post_from_sending_state(state: dict[str, Any]) -> Post:
    """Rebuild the post recorded by a ``sending:<job>`` audio-stage intent."""
    card_path = state.get("card_path")
    return Post(
        channel_id=int(state["channel_id"]),
        post_key=str(state["post_key"]),
        spotify_id=state.get("spotify_id") or None,
        file_unique_id=state.get("file_unique_id") or None,
        card_path=Path(card_path) if card_path else None,
        photo_message_id=(
            int(state["photo_message_id"])
            if state.get("photo_message_id") is not None
            else None
        ),
        audio_message_id=(
            int(state["audio_message_id"])
            if state.get("audio_message_id") is not None
            else None
        ),
        posted_at=str(state.get("posted_at") or utcnow_iso()),
    )


def parse_sending_state(raw: Any) -> dict[str, Any] | None:
    """Parse persisted sending JSON; ``None`` means it is unusable."""
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


class PublishError(RuntimeError):
    """A publication step failed and the job must not be marked done."""

    def __init__(
        self,
        message: str,
        *,
        status: JobStatus = "failed",
        review_pending: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.review_pending = review_pending


_REASON_TEXT: dict[str, str] = {
    "no_candidates": "поиск не дал подходящих кандидатов",
    "below_threshold": "не нашлось достаточно точного совпадения",
    "duration_mismatch": "найденные версии не совпали по длительности",
    "download_failed": "не удалось скачать аудио",
    "bot_check": "YouTube просит подтвердить, что вы не бот; обновите cookies",
    "geo_blocked": "видео недоступно в регионе",
    "age_restricted": "видео с возрастным ограничением",
}


def _reason_text(reason: str) -> str:
    return _REASON_TEXT.get(reason, "причина не определена")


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
        pause_gate: PauseGate | None = None,
    ) -> None:
        self.db = db
        self.acquirer = acquirer
        self.renderer = renderer
        self.sender = sender
        self.settings = settings
        self.http = http
        self.queue = queue if queue is not None else JobQueue(db)
        self.pause_gate = pause_gate or PauseGate(db)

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
            recovered = await self._recover_sending(job, orphan_key)
            if recovered is not None:
                return recovered

            existing = await self._find_existing_post(job)
            if existing is not None:
                logger.info(
                    "job %s is already published as %s; skipping send",
                    job_id,
                    existing.post_key,
                )
                await self._finish_duplicate(job, existing, orphan_key)
                return existing

            # Do the cheap pause check before downloading/transcoding audio;
            # the send itself is guarded atomically below as well.
            if await self.pause_gate.is_paused():
                await self._release_paused(job)
                raise PublishPaused("публикация приостановлена")

            track = await self._resolve_track(job)
            audio_source, audio_source_name = await self._resolve_audio(job, track)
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
                        source=audio_source_name,
                    )
                )

            # A manual drop always shows «Из канала» and the channel-wide post
            # number, even when the same track is also in liked/playlists.
            is_manual = job.kind == "manual" or job.raw_message_id is not None
            source = (
                await self.db.get_primary_source(track.spotify_id)
                if track.spotify_id and not is_manual
                else None
            )
            post_position = (
                source.position
                if not is_manual and source is not None and source.position
                else await self.db.count_posts(channel_id) + 1
            )
            source_name = (
                MANUAL_SOURCE_NAME
                if is_manual
                else (
                    source.collection_name
                    if source is not None and source.collection_name
                    else MANUAL_SOURCE_NAME
                )
            )
            cover_cache = self.settings.state_dir / "cache" / "covers"
            cover = await fetch_cover(track, self.http, cover_cache)
            if cover is None:
                cover = extract_embedded_cover(
                    audio_source, cover_cache, f"local-{post_key}"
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
                source_icon="download" if is_manual else _source_icon(source),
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

            # Persist what Telegram already accepted after every send. A crash
            # between sendAudio and the posts insert can then be finalized at
            # startup without deleting the photo or sending either media again.
            sending: dict[str, Any] = {
                "job_id": job_id,
                "channel_id": channel_id,
                "post_key": post_key,
                "spotify_id": track.spotify_id or None,
                "file_unique_id": job.file_unique_id,
                "card_path": str(card_path),
                "raw_chat_id": job.raw_chat_id,
                "raw_message_id": job.raw_message_id,
                "photo_message_id": None,
                "audio_message_id": None,
            }

            async def mark_photo(message_id: int) -> None:
                sending.update(
                    {"stage": "photo", "photo_message_id": message_id}
                )
                await self._write_sending(job_id, sending)
                await self.db.set_state(
                    orphan_key, f"{channel_id}:{message_id}"
                )

            async def mark_audio(message_id: int) -> None:
                sending.update(
                    {
                        "stage": "audio",
                        "audio_message_id": message_id,
                        "posted_at": utcnow_iso(),
                    }
                )
                await self._write_sending(job_id, sending)

            async with self.pause_gate.sending():
                link = await self.sender.send_post(
                    channel_id,
                    card_path,
                    audio_path,
                    cover,
                    track,
                    raw_chat_id=job.raw_chat_id,
                    raw_message_id=job.raw_message_id,
                    on_photo_sent=mark_photo,
                    on_audio_sent=mark_audio,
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
        except PublishPaused:
            await self._release_paused(job)
            raise
        except Exception as exc:
            logger.exception("publish job %s failed", job_id)
            try:
                intent = await self._read_sending(job_id)
            except Exception:
                logger.warning(
                    "could not read sending state for job %s",
                    job_id,
                    exc_info=True,
                )
                intent = None
            if intent is not None and intent.get("stage") == "audio":
                # The audio is already live. Finalize the post instead of
                # retrying the send, which is what used to orphan audio.
                try:
                    recovered_post = await self._finalize_sending_audio(
                        job, intent, orphan_key
                    )
                except Exception:
                    logger.exception(
                        "could not finalize audio-sent job %s; keeping intent",
                        job_id,
                    )
                    await self._record_failure(
                        job, exc, status="failed", mark_manual_failed=False
                    )
                    raise
                await self._after_recovery(job, recovered_post)
                return recovered_post

            try:
                if await self._delete_orphan(orphan_key):
                    await self._delete_sending(job_id)
            except Exception:
                logger.warning(
                    "could not clear partial-send state for job %s",
                    job_id,
                    exc_info=True,
                )
            status: JobStatus = (
                exc.status if isinstance(exc, PublishError) else "failed"
            )
            await self._record_failure(job, exc, status=status)
            raise


    async def _write_sending(
        self, job_id: int, state: dict[str, Any]
    ) -> None:
        await self.db.set_state(
            sending_key(job_id), json.dumps(state, ensure_ascii=False)
        )

    async def _read_sending(self, job_id: int) -> dict[str, Any] | None:
        raw = await self.db.get_state(sending_key(job_id))
        if raw is None:
            return None
        state = parse_sending_state(raw)
        if state is None:
            logger.warning("malformed sending state for job %s: %r", job_id, raw)
            await self._delete_sending(job_id)
        return state

    async def _delete_sending(self, job_id: int) -> None:
        await self.db.execute(
            "DELETE FROM runtime_state WHERE key=?", (sending_key(job_id),)
        )

    async def _clear_sending_state(
        self, job_id: int, orphan_key: str
    ) -> None:
        async with self.db.transaction():
            await self.db.execute(
                "DELETE FROM runtime_state WHERE key IN (?, ?)",
                (sending_key(job_id), orphan_key),
            )

    async def _recover_sending(
        self, job: Job, orphan_key: str
    ) -> Post | None:
        """Recover an interrupted send before doing any new Telegram work.

        ``audio`` is already live: record the post and finish. ``photo`` is
        only half a post: remove it (or refuse to continue while it exists)
        and publish from scratch.
        """
        if job.id is None:
            return None
        state = await self._read_sending(job.id)
        if state is None:
            return None

        stage = state.get("stage")
        if stage == "audio":
            logger.warning(
                "job %s has live audio from an interrupted send; finalizing",
                job.id,
            )
            post = await self._finalize_sending_audio(job, state, orphan_key)
            await self._after_recovery(job, post)
            return post

        if stage == "photo":
            channel_id = state.get("channel_id")
            photo_id = state.get("photo_message_id")
            if channel_id is not None and photo_id is not None:
                deleted = await self.sender.delete_message(
                    int(channel_id), int(photo_id)
                )
                if deleted is False:
                    await self._notify_delete_failure(
                        int(channel_id), int(photo_id)
                    )
                    raise PublishError(
                        "cannot clear the incomplete photo "
                        f"{photo_id} in channel {channel_id}"
                    )
            logger.info("removed the incomplete photo of job %s", job.id)
        await self._clear_sending_state(job.id, orphan_key)
        return None

    async def _finalize_sending_audio(
        self, job: Job, state: dict[str, Any], orphan_key: str
    ) -> Post:
        if job.id is None:
            raise PublishError("cannot finalize a job without an id")
        post = post_from_sending_state(state)
        return await self._complete_job(job.id, post, orphan_key)

    async def _after_recovery(self, job: Job, post: Post) -> None:
        """Best-effort bookkeeping for a post recovered from sending state."""
        try:
            await self.db.set_state("last_publish", post.posted_at)
        except Exception:
            logger.warning("could not record last_publish", exc_info=True)
        await self._set_manual_status(job, "posted")
        await self._delete_raw(job)
        url = ""
        try:
            if post.photo_message_id is not None:
                url = await self.sender.post_url(
                    post.channel_id, post.photo_message_id
                )
        except Exception:
            logger.warning("could not build a recovery post link", exc_info=True)
        try:
            await self.sender.notify_owner(
                f"✅ Пост восстановлен после сбоя\n{url}".rstrip()
            )
        except Exception:
            logger.warning("could not notify owner", exc_info=True)

    async def _delete_raw(self, job: Job) -> None:
        if job.raw_chat_id is None or job.raw_message_id is None:
            return
        try:
            deleted = await self.sender.delete_message(
                job.raw_chat_id, job.raw_message_id
            )
        except Exception:
            logger.warning(
                "could not delete the raw message %s",
                job.raw_message_id,
                exc_info=True,
            )
            deleted = False
        if deleted is False:
            try:
                await self.sender.notify_owner(
                    "Пост восстановлен, но исходное сообщение "
                    f"{job.raw_message_id} в чате {job.raw_chat_id} "
                    "удалить не удалось."
                )
            except Exception:
                logger.warning("could not notify owner", exc_info=True)

    async def _notify_delete_failure(
        self, channel_id: int, message_id: int
    ) -> None:
        try:
            await self.sender.notify_owner(
                f"Не удалось удалить фото {message_id} в канале "
                f"{channel_id}; удалите его вручную."
            )
        except Exception:
            logger.warning("could not notify owner", exc_info=True)

    async def _release_paused(self, job: Job) -> None:
        """Leave a paused job pending; no attempt, error or cadence change."""
        if job.id is not None:
            try:
                await self.db.release_job(job.id)
            except Exception:
                logger.warning(
                    "could not release paused job %s", job.id, exc_info=True
                )

    async def _record_failure(
        self,
        job: Job,
        exc: BaseException,
        *,
        status: JobStatus,
        mark_manual_failed: bool = True,
    ) -> None:
        if job.id is not None:
            try:
                await self.queue.fail(job.id, str(exc), status=status)
            except Exception:
                logger.warning(
                    "could not mark job %s as failed", job.id, exc_info=True
                )
        if mark_manual_failed:
            await self._set_manual_status(job, "failed")
        if isinstance(exc, PublishError) and exc.review_pending:
            return
        try:
            detail = str(exc).strip() or exc.__class__.__name__
            if not detail.startswith(("❌", "⚠️")):
                detail = f"❌ Ошибка публикации: {detail}"
            await self.sender.notify_owner(detail)
        except Exception:
            logger.warning("could not notify owner", exc_info=True)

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
        text = f"✅ Уже опубликовано\n{url}".rstrip()
        if job.raw_chat_id is not None and job.raw_message_id is not None:
            try:
                deleted = await self.sender.delete_message(
                    job.raw_chat_id, job.raw_message_id
                )
            except Exception:
                logger.warning(
                    "could not delete the duplicate raw message %s",
                    job.raw_message_id,
                    exc_info=True,
                )
                deleted = False
            if deleted is False:
                text += ". Исходное сообщение удалить не удалось."
        try:
            await self.sender.notify_owner(text)
        except Exception:
            logger.warning("could not notify owner", exc_info=True)

    async def _complete_job(
        self, job_id: int, post: Post, orphan_key: str
    ) -> Post:
        try:
            async with self.db.transaction():
                await self.queue.complete(job_id, post)
                # Same transaction: a crash cannot leave a stale marker that
                # cleanup would mistake for a partial post.
                await self.db.execute(
                    "DELETE FROM runtime_state WHERE key IN (?, ?)",
                    (orphan_key, sending_key(job_id)),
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
                "DELETE FROM runtime_state WHERE key IN (?, ?)",
                (orphan_key, sending_key(job_id)),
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

    async def _resolve_audio(self, job: Job, track: Track) -> tuple[Path, str]:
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
            return path, file.source or "manual"

        acquired = await self.acquirer.acquire(track)
        if acquired is None:
            review = (
                await self.db.get_pending_review(track.spotify_id)
                if track.spotify_id
                else None
            )
            if review is not None:
                if review.notified_at is None:
                    try:
                        await self.sender.notify_owner_review(track, review)
                        if review.id is not None:
                            await self.db.mark_review_notified(review.id)
                    except Exception:
                        logger.warning("could not send review DM", exc_info=True)
                raise PublishError(
                    "Нужно подтвердить спорный кандидат в личных сообщениях.",
                    status="missing",
                    review_pending=True,
                )
            report = (
                await self.db.get_match_report(track.spotify_id)
                if track.spotify_id
                else None
            )
            reason = report.reason_code.value if report is not None else "no_candidates"
            raise PublishError(
                "Не удалось найти проверенную аудиоверсию для "
                f"«{track.artist} — {track.title}». "
                f"Причина: {_reason_text(reason)}.",
                status="missing",
            )
        path = Path(acquired.path)
        if not path.is_file():
            raise PublishError(f"acquired audio disappeared: {path}")
        return path, acquired.file.source or "unknown"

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

    async def _delete_orphan(self, orphan_key: str) -> bool:
        """Delete a partially posted photo; ``False`` means the marker stays."""
        raw = await self.db.get_state(orphan_key)
        if raw is None:
            return True
        try:
            channel_value, message_value = str(raw).split(":", 1)
            channel_id = int(channel_value)
            message_id = int(message_value)
        except ValueError:
            logger.warning("malformed orphan photo state %s=%s", orphan_key, raw)
            await self.db.execute(
                "DELETE FROM runtime_state WHERE key=?", (orphan_key,)
            )
            return True
        try:
            deleted = await self.sender.delete_message(channel_id, message_id)
        except Exception:
            logger.warning(
                "could not delete orphan photo from state %s=%s",
                orphan_key,
                raw,
                exc_info=True,
            )
            return False
        if deleted is False:
            logger.warning(
                "Telegram refused to delete orphan photo %s in %s; keeping state",
                message_id,
                channel_id,
            )
            await self._notify_delete_failure(channel_id, message_id)
            return False
        await self.db.execute(
            "DELETE FROM runtime_state WHERE key=?", (orphan_key,)
        )
        return True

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
