"""Manual channel drops: Spotify links, files, deduplication and queueing."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..audio.analyze import analyze_file
from ..config import Settings
from ..db import Database
from ..models import (
    Job,
    ManualIngestStatus,
    Post,
    Track,
)
from ..models import ManualIngest as ManualIngestRecord
from ..queue import JobQueue
from ..spotify.client import SpotifyClient
from .download import FileTooLarge, TelegramFileDownloader
from .sender import TelegramSender

logger = logging.getLogger(__name__)

IngestStatus = Literal["queued", "duplicate", "failed", "ignored"]

_TRACK_URL_RE = re.compile(
    r"open\.spotify\.com/(?:intl-[A-Za-z-]+/)?track/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_TRACK_URI_RE = re.compile(r"spotify:track:([A-Za-z0-9_-]+)", re.IGNORECASE)


def extract_spotify_track_id(text: str | None) -> str | None:
    """Return the track id from a Spotify URL/URI, or ``None``.

    Both ``open.spotify.com/track/<id>`` (with optional locale prefix and
    query string) and ``spotify:track:<id>`` are accepted.
    """
    if not text:
        return None
    match = _TRACK_URI_RE.search(text)
    if match is not None:
        return match.group(1)
    match = _TRACK_URL_RE.search(text)
    return match.group(1) if match is not None else None


@dataclass(frozen=True, slots=True)
class IngestRequest:
    """Normalized ``channel_post`` data handed to :class:`ManualIngest`."""

    channel_id: int
    message_id: int
    update_id: int | None = None
    text: str | None = None
    audio_file_id: str | None = None
    document_file_id: str | None = None
    file_unique_id: str | None = None
    mime_type: str | None = None
    file_name: str | None = None


@dataclass(frozen=True, slots=True)
class IngestOutcome:
    """Result of one manual ingest attempt."""

    status: IngestStatus
    spotify_id: str | None = None
    message: str | None = None


class ManualIngest:
    """Turns a channel drop into a high-priority manual publish job."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        spotify: SpotifyClient,
        downloader: TelegramFileDownloader,
        queue: JobQueue,
        sender: TelegramSender,
    ) -> None:
        self.db = db
        self.settings = settings
        self.spotify = spotify
        self.downloader = downloader
        self.queue = queue
        self.sender = sender

    async def handle(self, req: IngestRequest) -> IngestOutcome:
        """Resolve, deduplicate and enqueue one channel post."""
        link_id = extract_spotify_track_id(req.text)
        file_id = req.audio_file_id or req.document_file_id
        if link_id is None and file_id is None:
            return IngestOutcome(
                "ignored", None, "нет Spotify-ссылки или файла"
            )

        ingest_key = f"{req.channel_id}:{req.message_id}"
        ingest = ManualIngestRecord(
            ingest_key=ingest_key,
            channel_id=req.channel_id,
            message_id=req.message_id,
            status="queued",
            update_id=req.update_id,
            file_unique_id=req.file_unique_id,
            spotify_id=link_id,
            raw_chat_id=req.channel_id,
            raw_message_id=req.message_id,
        )
        try:
            recorded = await self.db.record_manual_ingest(ingest)
        except Exception as exc:
            logger.exception("cannot record manual ingest %s", ingest_key)
            text = f"Не удалось принять ручной дроп {req.message_id}: {exc}"
            await self.sender.notify_owner(text)
            return IngestOutcome("failed", link_id, text)

        if not recorded:
            logger.info("ignoring replayed manual ingest %s", ingest_key)
            return IngestOutcome("ignored", link_id, "повторный апдейт")

        spotify_id = link_id
        try:
            track, file_path = await self._resolve(req, link_id, file_id)
            if track is not None:
                spotify_id = track.spotify_id

            duplicate = await self._find_duplicate(req, track)
            if duplicate is not None:
                return await self._duplicate(req, ingest, track, duplicate)

            existing_job = await self.db.find_job_for_manual(
                req.channel_id,
                track.spotify_id if track is not None else None,
                req.file_unique_id,
            )
            if (
                existing_job is not None
                and existing_job.kind == "manual"
                and existing_job.status in ("pending", "processing")
            ):
                return await self._already_queued(
                    req, ingest, track, existing_job
                )

            await self.queue.enqueue_manual(
                channel_id=req.channel_id,
                spotify_id=track.spotify_id if track is not None else None,
                file_path=file_path,
                file_unique_id=req.file_unique_id,
                raw_chat_id=req.channel_id,
                raw_message_id=req.message_id,
            )
            await self._mark(ingest_key, "queued", spotify_id)
            message = "в очереди" if track is not None else "без Spotify: в очереди"
            logger.info(
                "manual ingest %s queued spotify=%s file=%s",
                ingest_key,
                spotify_id,
                file_path,
            )
            return IngestOutcome("queued", spotify_id, message)
        except FileTooLarge as exc:
            text = f"Публикация отменена: {exc}"
            await self._fail(ingest_key, spotify_id, text)
            return IngestOutcome("failed", spotify_id, text)
        except Exception as exc:
            logger.exception("manual ingest %s failed", ingest_key)
            text = f"Не удалось принять ручной дроп {req.message_id}: {exc}"
            await self._fail(ingest_key, spotify_id, text)
            return IngestOutcome("failed", spotify_id, text)

    async def _resolve(
        self,
        req: IngestRequest,
        link_id: str | None,
        file_id: str | None,
    ) -> tuple[Track | None, Path | None]:
        """Resolve Spotify metadata and optionally download the attached file."""
        if link_id is not None:
            linked: Track | None
            try:
                linked = await self.spotify.get_track(link_id)
            except Exception:
                linked = await self.db.get_track(link_id)
                if linked is None:
                    raise
                logger.warning(
                    "Spotify metadata unavailable; using cached track %s", link_id
                )
            # The manual job has a foreign key to tracks.
            await self.db.upsert_track(linked)
            linked_file = (
                await self._download(req, file_id) if file_id is not None else None
            )
            return linked, linked_file

        if file_id is None:
            return None, None

        file_path = await self._download(req, file_id)
        audio = await asyncio.to_thread(analyze_file, file_path)
        duration_ms = (
            int(audio.duration_s * 1000) if audio.duration_s is not None else None
        )
        matched: Track | None = await self.spotify.search_track(
            audio.isrc,
            audio.title or "",
            audio.artist or "",
            duration_ms,
        )
        if matched is not None:
            await self.db.upsert_track(matched)
        return matched, file_path

    async def _download(self, req: IngestRequest, file_id: str) -> Path:
        return await self.downloader.download(
            file_id, req.file_unique_id or "", req.file_name
        )

    async def _find_duplicate(
        self, req: IngestRequest, track: Track | None
    ) -> Post | None:
        spotify_id = track.spotify_id if track is not None else None
        if spotify_id is None and req.file_unique_id is None:
            return None
        return await self.db.get_post(
            req.channel_id,
            spotify_id=spotify_id,
            file_unique_id=req.file_unique_id,
        )

    async def _already_queued(
        self,
        req: IngestRequest,
        ingest: ManualIngestRecord,
        track: Track | None,
        job: Job,
    ) -> IngestOutcome:
        """Reject a second drop without disturbing the pending manual job."""
        text = "Уже в очереди"
        if job.raw_chat_id is not None and job.raw_message_id is not None:
            try:
                link = await self.sender.post_url(
                    job.raw_chat_id, job.raw_message_id
                )
            except Exception:
                logger.exception("cannot build a link for the queued drop")
            else:
                text = f"{text}: {link}"

        try:
            deleted = await self.sender.delete_message(
                req.channel_id, req.message_id
            )
        except Exception:
            logger.exception(
                "cannot delete the duplicate raw message %s", req.message_id
            )
            deleted = False
        if deleted is False:
            text += ". Исходное сообщение удалить не удалось."

        await self.sender.notify_owner(text)
        spotify_id = track.spotify_id if track is not None else job.spotify_id
        await self._mark(ingest.ingest_key, "duplicate", spotify_id)
        logger.info(
            "manual ingest %s is already queued as job %s",
            ingest.ingest_key,
            job.id,
        )
        return IngestOutcome("duplicate", spotify_id, text)

    async def _duplicate(
        self,
        req: IngestRequest,
        ingest: ManualIngestRecord,
        track: Track | None,
        post: Post,
    ) -> IngestOutcome:
        link = None
        if post.photo_message_id is not None:
            link = await self.sender.post_url(post.channel_id, post.photo_message_id)
        text = "Уже было" + (f": {link}" if link else " (пост без ссылки)")

        deleted = await self.sender.delete_message(req.channel_id, req.message_id)
        if deleted is False:
            text += ". Исходное сообщение удалить не удалось."

        await self.sender.notify_owner(text)
        spotify_id = track.spotify_id if track is not None else post.spotify_id
        await self._mark(ingest.ingest_key, "duplicate", spotify_id)
        logger.info("manual ingest %s is a duplicate of %s", ingest.ingest_key, link)
        return IngestOutcome("duplicate", spotify_id, text)

    async def _mark(
        self,
        ingest_key: str,
        status: ManualIngestStatus,
        spotify_id: str | None,
    ) -> None:
        await self.db.execute(
            "UPDATE manual_ingest SET status=?, spotify_id=COALESCE(?, spotify_id) "
            "WHERE ingest_key=?",
            (status, spotify_id, ingest_key),
        )

    async def _fail(
        self, ingest_key: str, spotify_id: str | None, text: str
    ) -> None:
        try:
            await self._mark(ingest_key, "failed", spotify_id)
        except Exception:
            logger.exception("cannot mark manual ingest %s failed", ingest_key)
        await self.sender.notify_owner(text)
