"""Persistent job queue: priorities, atomic claims, completion and retries."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

from .db import Database
from .models import Job, JobKind, JobStatus, Post, Track, TrackSource

MANUAL_PRIORITY = 100
RETRY_BASE_SECONDS = 300
RETRY_MAX_SECONDS = 6 * 60 * 60
MISSING_RETRY_SECONDS = 24 * 60 * 60

BackfillOrder = Literal["oldest", "newest", "playlist"]


def order_key_for(
    track: Track,
    source: TrackSource | None,
    mode: BackfillOrder,
) -> int:
    """Ordering key for backfill: oldest/newest unix seconds or playlist position."""
    if mode == "playlist":
        if source is None or source.position is None:
            return 0
        return source.position
    if mode not in ("oldest", "newest"):
        raise ValueError(f"unknown backfill order: {mode}")

    raw = track.added_at or (source.added_at if source is not None else None)
    seconds: int | None = None
    if raw:
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            seconds = int(parsed.timestamp())
    if seconds is None:
        seconds = int(datetime.now(UTC).timestamp())
    return -seconds if mode == "newest" else seconds


class JobQueue:
    """Domain layer over the ``jobs`` and ``posts`` tables."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._claim_lock = asyncio.Lock()

    async def enqueue_scheduled(
        self,
        channel_id: int,
        track: Track,
        kind: JobKind,
        order_key: int,
    ) -> None:
        """Queue a backfill/steady job unless one already exists for the track."""
        await self.db.enqueue_job(
            channel_id=channel_id,
            spotify_id=track.spotify_id,
            kind=kind,
            order_key=order_key,
        )

    async def enqueue_manual(
        self,
        channel_id: int,
        spotify_id: str | None,
        file_path: Path | None,
        file_unique_id: str | None,
        raw_chat_id: int | None = None,
        raw_message_id: int | None = None,
    ) -> int:
        """Queue a manual drop, promoting a colliding scheduled job instead."""
        job = Job(
            channel_id=channel_id,
            spotify_id=spotify_id,
            file_path=file_path,
            file_unique_id=file_unique_id,
            kind="manual",
            priority=MANUAL_PRIORITY,
            raw_chat_id=raw_chat_id,
            raw_message_id=raw_message_id,
        )
        try:
            return await self.db.insert_job(job)
        except sqlite3.IntegrityError:
            existing = await self.db.find_job_for_manual(
                channel_id, spotify_id, file_unique_id
            )
            if existing is None or existing.id is None:
                raise
            await self.db.promote_manual_job(
                existing.id,
                channel_id=channel_id,
                spotify_id=spotify_id,
                file_path=file_path,
                file_unique_id=file_unique_id,
                raw_chat_id=raw_chat_id,
                raw_message_id=raw_message_id,
                priority=MANUAL_PRIORITY,
            )
            return existing.id

    async def claim(self, channel_id: int, kind: str | None = None) -> Job | None:
        """Atomically claim the next pending job for a channel."""
        async with self._claim_lock:
            return await self.db.claim_job(
                channel_id, cast(JobKind | None, kind)
            )

    async def complete(self, job_id: int, post: Post) -> None:
        """Insert the post and mark the job done atomically."""
        await self.db.complete_job(job_id, post)

    async def fail(
        self, job_id: int, error: str, status: JobStatus = "failed"
    ) -> None:
        """Record a failed attempt and set the next retry time."""
        row = await self.db.fetch_one("SELECT attempts FROM jobs WHERE id=?", (job_id,))
        attempts = int(row["attempts"]) if row is not None else 0
        if status == "missing":
            delay = MISSING_RETRY_SECONDS
        else:
            delay = min(RETRY_BASE_SECONDS * (2**attempts), RETRY_MAX_SECONDS)
        available_at = (
            datetime.now(UTC) + timedelta(seconds=delay)
        ).isoformat(timespec="seconds")
        await self.db.fail_job(job_id, error, status, available_at)

    async def cancel_inactive(self, channel_id: int) -> int:
        """Cancel pending scheduled jobs whose track lost every source."""
        return await self.db.cancel_inactive_jobs(channel_id)
