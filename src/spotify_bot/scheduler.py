"""APScheduler ticks for publishing, polling, backup and maintenance."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .backup import backup_database
from .config import Settings
from .db import Database
from .models import Job, Post, utcnow_iso
from .pause import PauseGate, PublishPaused
from .publish import SENDING_KEY_PREFIX, parse_sending_state, post_from_sending_state
from .queue import JobQueue
from .telegram.health import HealthState
from .telegram.sender import TelegramSender

logger = logging.getLogger(__name__)

BACKFILL_INTERVAL_MIN = 10
STEADY_INTERVAL_H = 3
PROCESSING_STALE_S = 10 * 60
MANUAL_RECONCILE_AGE_S = 10 * 60
TMP_MAX_AGE_S = 24 * 60 * 60
CARD_MAX_AGE_S = 30 * 24 * 60 * 60
POLL_FAILURE_DM_THRESHOLD = 3
RECONCILE_DM_TEXT = (
    "Не удалось поставить ручной дроп в очередь — перекинь ещё раз."
)


class Publisher(Protocol):
    """The publish service surface the scheduler needs."""

    sender: TelegramSender

    async def publish_job(self, job: Job) -> Post: ...


class Poller(Protocol):
    """The Spotify poller surface the scheduler needs."""

    async def poll(self, channel_id: int) -> object: ...


class Scheduler:
    """Channel-scoped cadence state plus daily maintenance ticks."""

    def __init__(
        self,
        db: Database,
        queue: JobQueue,
        publish: Publisher,
        poller: Poller,
        settings: Settings,
        health: HealthState,
        clock: Callable[[], float] = time.time,
        pause_gate: PauseGate | None = None,
    ) -> None:
        self.db = db
        self.queue = queue
        self.publish = publish
        self.poller = poller
        self.settings = settings
        self.health = health
        self.clock = clock
        self.pause_gate = pause_gate or PauseGate(db)
        self.channel_id = settings.active_channel_id
        self._scheduler: AsyncIOScheduler | None = None
        self._publish_lock = asyncio.Lock()

    async def publish_tick(self) -> None:
        self._touch()
        if await self.pause_gate.is_paused():
            self.health.last_error = None
            return
        try:
            await self._publish_due_job()
        except Exception as exc:  # noqa: BLE001 - one bad tick must not kill APScheduler
            self._record_error(exc)
        else:
            self.health.last_error = None

    async def publish_manual(self) -> bool:
        """Publish a freshly queued manual drop without waiting for the tick."""
        self._touch()
        if await self.pause_gate.is_paused():
            return False
        try:
            job = await self.queue.claim(self.channel_id, kind="manual")
            if job is None:
                return False
            return await self._publish_one(job)
        except Exception as exc:  # noqa: BLE001 - manual trigger is best effort
            self._record_error(exc)
            return False

    async def poll_tick(self) -> None:
        self._touch()
        try:
            await self._poll_once()
        except Exception as exc:  # noqa: BLE001 - polling failures are reported, not fatal
            self._record_error(exc)
        else:
            self.health.last_error = None

    async def backup_tick(self) -> None:
        self._touch()
        try:
            await asyncio.to_thread(
                backup_database,
                self.settings.db_path,
                self.settings.state_dir / "backup",
                keep=7,
            )
        except Exception as exc:  # noqa: BLE001 - backup failure is reported and retried tomorrow
            self._record_error(exc)
            await self._notify(f"⚠️ Бэкап базы не удался: {exc}")
            return
        self.health.last_error = None
        await self.db.set_state("last_backup_at", self._now())

    async def cleanup_tick(self) -> None:
        self._touch()
        try:
            await self._cleanup()
        except Exception as exc:  # noqa: BLE001 - cleanup failures are logged, not fatal
            self._record_error(exc)
        else:
            self.health.last_error = None

    async def startup_recovery(self) -> None:
        """Recover a previous crash before the first poll/publish.

        At startup there is no other publisher, so every ``processing`` job is
        stale. Jobs with a durable ``sending`` intent are finalized first:
        audio-stage posts are recorded instead of resent, and photo-stage
        photos are removed. Queued manual ingests with no job are reconciled.
        """
        await self._recover_sending_states()
        await self.db.execute(
            "UPDATE jobs SET status='pending', updated_at=? "
            "WHERE status='processing'",
            (self._iso(self._now()),),
        )
        await self._cleanup_orphan_photos()
        await self.reconcile_manual_ingests()

    async def _recover_sending_states(self) -> int:
        """Finalize or roll back sends interrupted between photo and posts."""
        rows = await self.db.fetch_all(
            "SELECT key, value FROM runtime_state "
            f"WHERE key LIKE '{SENDING_KEY_PREFIX}%'"
        )
        recovered = 0
        for row in rows:
            key = str(row["key"])
            state = parse_sending_state(str(row["value"]))
            job_id_raw = key.removeprefix(SENDING_KEY_PREFIX)
            job_id = int(job_id_raw) if job_id_raw.isdigit() else None
            if job_id is None and state is not None:
                candidate = state.get("job_id")
                job_id = int(candidate) if isinstance(candidate, int) else None
            if state is None:
                logger.warning("malformed sending state %s=%s", key, row["value"])
                await self.db.execute(
                    "DELETE FROM runtime_state WHERE key=?", (key,)
                )
                continue

            stage = state.get("stage")
            if stage == "audio":
                await self._recover_audio_sending(key, job_id, state)
                recovered += 1
                continue

            if stage == "photo":
                deleted = await self._delete_sending_photo(state)
                if not deleted:
                    # Keep the intent: a retry must clear the photo first.
                    continue
            if job_id is not None:
                await self.db.execute(
                    "DELETE FROM runtime_state WHERE key IN (?, ?)",
                    (key, f"orphan_photo:{job_id}"),
                )
            else:
                await self.db.execute(
                    "DELETE FROM runtime_state WHERE key=?", (key,)
                )

        return recovered

    async def _recover_audio_sending(
        self, key: str, job_id: int | None, state: dict[str, Any]
    ) -> None:
        """A crash after audio: record the post and mark the job done."""
        try:
            post = post_from_sending_state(state)
        except (KeyError, TypeError, ValueError):
            logger.exception("cannot rebuild post from sending state %s", key)
            return

        existing = await self.db.get_post(
            post.channel_id,
            spotify_id=post.spotify_id,
            file_unique_id=post.file_unique_id,
        )
        try:
            async with self.db.transaction():
                if existing is None:
                    await self.db.insert_post(post)
                if job_id is not None:
                    await self.db.execute(
                        "UPDATE jobs SET status='done', last_error=NULL, "
                        "available_at=NULL, updated_at=? WHERE id=?",
                        (utcnow_iso(), job_id),
                    )
                    await self.db.execute(
                        "DELETE FROM runtime_state WHERE key IN (?, ?)",
                        (key, f"orphan_photo:{job_id}"),
                    )
                else:
                    await self.db.execute(
                        "DELETE FROM runtime_state WHERE key=?", (key,)
                    )
        except sqlite3.IntegrityError:
            # Another row owns the same Spotify/file identity. The live post
            # still exists; leave the marker for a human instead of guessing.
            logger.exception("cannot insert recovered post from %s", key)
            return

        if job_id is not None:
            raw_chat_id = state.get("raw_chat_id")
            raw_message_id = state.get("raw_message_id")
            if raw_chat_id is not None and raw_message_id is not None:
                sender = self._sender()
                if sender is not None:
                    deleted = await sender.delete_message(
                        int(raw_chat_id), int(raw_message_id)
                    )
                    if deleted is False:
                        await self._notify(
                            "Пост восстановлен, но исходное сообщение "
                            f"{raw_message_id} удалить не удалось."
                        )
                await self.db.execute(
                    "UPDATE manual_ingest SET status='posted' "
                    "WHERE ingest_key=?",
                    (f"{post.channel_id}:{raw_message_id}",),
                )
        logger.warning("recovered audio-stage post %s from %s", post.post_key, key)

    async def _delete_sending_photo(self, state: dict[str, Any]) -> bool:
        channel_id = state.get("channel_id")
        photo_id = state.get("photo_message_id")
        if channel_id is None or photo_id is None:
            return True
        sender = self._sender()
        if sender is None:
            logger.warning("no sender to remove a sending-stage photo")
            return False
        deleted = await sender.delete_message(int(channel_id), int(photo_id))
        if deleted is False:
            await self._notify(
                f"Не удалось удалить фото {photo_id} в канале "
                f"{channel_id}; удалите его вручную."
            )
            return False
        return True

    async def reconcile_manual_ingests(self) -> int:
        """Fail stale ``queued`` ingests that never produced a job.

        Idempotent: only rows still ``queued`` are selected, and the update is
        guarded by the same status. Returns the number of failed rows.
        """
        cutoff = self._iso(self._now() - MANUAL_RECONCILE_AGE_S)
        rows = await self.db.fetch_all(
            """
            SELECT mi.ingest_key
            FROM manual_ingest AS mi
            WHERE mi.status = 'queued'
              AND mi.created_at <= ?
              AND NOT EXISTS (
                SELECT 1 FROM jobs AS j
                WHERE (
                    j.raw_chat_id = mi.raw_chat_id
                    AND j.raw_message_id = mi.raw_message_id
                  )
                  OR (
                    j.channel_id = mi.channel_id
                    AND j.raw_message_id = mi.message_id
                  )
                  OR (
                    mi.file_unique_id IS NOT NULL
                    AND j.channel_id = mi.channel_id
                    AND j.file_unique_id = mi.file_unique_id
                  )
              )
            """,
            (cutoff,),
        )
        if not rows:
            return 0

        sender = self._sender()
        for row in rows:
            await self.db.execute(
                "UPDATE manual_ingest SET status='failed' "
                "WHERE ingest_key=? AND status='queued'",
                (row["ingest_key"],),
            )
            if sender is not None:
                await sender.notify_owner(RECONCILE_DM_TEXT)
        return len(rows)

    def start(self) -> None:
        """Start APScheduler with one-minute publishing and daily upkeep."""
        if self._scheduler is not None:
            return
        scheduler = AsyncIOScheduler(timezone=self.settings.tz)
        common: dict[str, object] = {
            "max_instances": 1,
            "coalesce": True,
            "misfire_grace_time": 60,
        }
        scheduler.add_job(
            self.publish_tick,
            "interval",
            seconds=60,
            id="publish_tick",
            **common,
        )
        scheduler.add_job(
            self.poll_tick,
            "interval",
            minutes=self.settings.spotify_poll_interval_min,
            id="poll_tick",
            **common,
        )
        scheduler.add_job(
            self.backup_tick,
            "cron",
            hour=3,
            minute=30,
            id="backup_tick",
            **common,
        )
        scheduler.add_job(
            self.cleanup_tick,
            "cron",
            hour=4,
            minute=0,
            id="cleanup_tick",
            **common,
        )
        # Recover before the first publish tick. Task 10 can also await
        # ``startup_recovery()`` explicitly before polling.
        scheduler.add_job(
            self.startup_recovery,
            "date",
            run_date=datetime.now(UTC),
            id="startup_recovery",
            **common,
        )
        scheduler.start()
        self._scheduler = scheduler
        # The scheduler is alive before the first interval tick fires; keep
        # /healthz green during the first minute after startup.
        self._touch()

    def shutdown(self) -> None:
        if self._scheduler is None:
            return
        try:
            self._scheduler.shutdown(wait=False)
        finally:
            self._scheduler = None

    async def _publish_due_job(self) -> None:
        now = self._now()

        if await self.pause_gate.is_paused():
            return

        job = await self.queue.claim(self.channel_id, kind="manual")
        if job is not None:
            await self._publish_one(job)
            return

        if self._cadence_ready(
            now,
            await self._last_at("last_backfill_at"),
            self.settings.backfill_interval_min * 60,
        ):
            claimed_any = False
            batch = max(1, self.settings.backfill_batch_size)
            for _ in range(batch):
                if await self.pause_gate.is_paused():
                    break
                job = await self.queue.claim(self.channel_id, kind="backfill")
                if job is None:
                    break
                claimed_any = True
                if not await self._publish_one(job):
                    if await self.pause_gate.is_paused():
                        break
                    # A missing/broken track must not stop the rest of the
                    # archive; keep filling the channel.
                    continue
            if claimed_any:
                await self._set_last("last_backfill_at", now)
                return

        # The initial archive must drain before steady posts start.
        if await self._has_pending_backfill():
            return

        if self._cadence_ready(
            now,
            await self._last_at("last_steady_at"),
            self.settings.steady_interval_h * 3600,
        ):
            if await self.pause_gate.is_paused():
                return
            job = await self.queue.claim(self.channel_id, kind="steady")
            if job is not None and await self._publish_one(job):
                await self._set_last("last_steady_at", now)

    async def _publish_one(self, job: Job) -> bool:
        """Publish one job; job-level failures are not scheduler failures."""
        try:
            async with self._publish_lock:
                await self.publish.publish_job(job)
        except PublishPaused:
            # The publisher returned the job to ``pending``. Neither a cadence
            # timestamp nor an error is recorded for a user-requested pause.
            logger.info("publish job %s paused before send", job.id)
            return False
        except Exception:
            logger.warning(
                "publish job %s failed; PublishService logged and notified",
                job.id,
                exc_info=True,
            )
            return False
        return True

    async def _poll_once(self) -> None:
        try:
            await self.poller.poll(self.channel_id)
        except Exception:
            failures = await self._bump_poll_failures()
            if failures == POLL_FAILURE_DM_THRESHOLD:
                await self._notify(
                    "⚠️ Spotify polling failed "
                    f"{failures} times in a row; check auth and network."
                )
            raise
        await self._set_last("last_poll_at", self._now())
        await self.db.set_state(self._state_key("poll_failures"), 0)

    async def _cleanup(self) -> None:
        now = self._now()
        now_iso = self._iso(now)
        processing_cutoff = self._iso(now - PROCESSING_STALE_S)

        await self.db.execute(
            "UPDATE jobs SET status='pending', updated_at=? "
            "WHERE status='processing' AND updated_at <= ?",
            (now_iso, processing_cutoff),
        )
        # A track removed while its job was failed/missing can never become
        # publishable again; cancel it so a later re-add can enqueue anew.
        await self.db.execute(
            "UPDATE jobs SET status='cancelled', updated_at=? "
            "WHERE status IN ('failed', 'missing') "
            "AND kind IN ('backfill', 'steady') "
            "AND spotify_id IS NOT NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM track_sources AS s "
            "  WHERE s.spotify_id = jobs.spotify_id AND s.active = 1"
            ")",
            (now_iso,),
        )
        # Failed and missing jobs are retried once their backoff has elapsed.
        # Scheduled jobs whose track lost every active source must not come
        # back to life between polls; manual jobs always retry.
        await self.db.execute(
            "UPDATE jobs SET status='pending', available_at=NULL, updated_at=? "
            "WHERE status IN ('failed', 'missing') "
            "AND (available_at IS NULL OR available_at <= ?) "
            "AND (kind='manual' OR EXISTS ("
            "  SELECT 1 FROM track_sources AS s "
            "  WHERE s.spotify_id = jobs.spotify_id AND s.active = 1"
            "))",
            (now_iso, now_iso),
        )
        self._cleanup_tmp(now)
        await self._cleanup_cards(now)
        await self._cleanup_orphan_photos()
        await self.reconcile_manual_ingests()

    async def _cleanup_cards(self, now: float) -> None:
        """Delete old card files that no ``posts`` row references."""
        cards = self.settings.state_dir / "cards"
        if not cards.is_dir():
            return
        rows = await self.db.fetch_all(
            "SELECT card_path FROM posts WHERE card_path IS NOT NULL"
        )
        referenced = {str(row["card_path"]) for row in rows}
        cutoff = now - CARD_MAX_AGE_S
        for path in cards.rglob("*"):
            try:
                if (
                    path.is_file()
                    and str(path) not in referenced
                    and path.stat().st_mtime < cutoff
                ):
                    path.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "cannot remove stale card %s", path, exc_info=True
                )

    def _cleanup_tmp(self, now: float) -> None:
        tmp = self.settings.state_dir / "tmp"
        if not tmp.is_dir():
            return
        cutoff = now - TMP_MAX_AGE_S
        for path in tmp.rglob("*"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                logger.warning("cannot remove stale tmp file %s", path, exc_info=True)

    async def _cleanup_orphan_photos(self) -> None:
        rows = await self.db.fetch_all(
            "SELECT key, value FROM runtime_state "
            "WHERE key LIKE 'orphan_photo:%'"
        )
        sender = self._sender()
        if sender is None:
            return
        for row in rows:
            key = str(row["key"])
            raw = str(row["value"])
            try:
                channel_value, message_value = raw.split(":", 1)
                channel_id = int(channel_value)
                message_id = int(message_value)
            except ValueError:
                logger.warning("malformed orphan photo state %s=%s", key, raw)
                await self.db.execute(
                    "DELETE FROM runtime_state WHERE key=?", (key,)
                )
                continue

            job_id_raw = key.removeprefix("orphan_photo:")
            job_done = False
            if job_id_raw.isdigit():
                sending = await self.db.get_state(
                    f"{SENDING_KEY_PREFIX}{job_id_raw}"
                )
                if sending is not None:
                    # Recovery owns this photo; deleting it now would destroy
                    # a post whose audio is already live.
                    continue
                job_done = (
                    await self.db.scalar(
                        "SELECT status FROM jobs WHERE id=?",
                        (int(job_id_raw),),
                    )
                    == "done"
                )
            post_exists = await self.db.scalar(
                "SELECT 1 FROM posts WHERE channel_id=? AND photo_message_id=?",
                (channel_id, message_id),
            )
            if job_done or post_exists:
                # The post is live; only the stale recovery marker is left.
                await self.db.execute(
                    "DELETE FROM runtime_state WHERE key=?", (key,)
                )
                continue

            try:
                deleted = await sender.delete_message(channel_id, message_id)
            except Exception:
                logger.warning(
                    "could not delete orphan photo %s in %s",
                    message_id,
                    channel_id,
                    exc_info=True,
                )
                continue
            if deleted is False:
                logger.warning(
                    "Telegram refused to delete orphan photo %s in %s; "
                    "keeping state",
                    message_id,
                    channel_id,
                )
                await self._notify(
                    f"Не удалось удалить фото {message_id} в канале "
                    f"{channel_id}; удалите его вручную."
                )
                continue
            await self.db.execute("DELETE FROM runtime_state WHERE key=?", (key,))

    async def _has_pending_backfill(self) -> bool:
        value = await self.db.scalar(
            "SELECT 1 FROM jobs WHERE channel_id=? AND status='pending' "
            "AND kind='backfill' LIMIT 1",
            (self.channel_id,),
        )
        return bool(value)

    @staticmethod
    def _cadence_ready(
        now: float, last_at: float | None, interval_s: float
    ) -> bool:
        return last_at is None or now - last_at >= interval_s

    def _touch(self) -> None:
        self.health.last_tick_at = self._now()

    def _record_error(self, exc: BaseException) -> None:
        self.health.last_error = f"{type(exc).__name__}: {exc}"
        logger.error("scheduler tick failed: %s", exc, exc_info=exc)

    def _now(self) -> float:
        return self.clock()

    @staticmethod
    def _iso(epoch: float) -> str:
        return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")

    def _state_key(self, name: str) -> str:
        return f"{name}:{self.channel_id}"

    async def _last_at(self, name: str) -> float | None:
        raw = await self.db.get_state(self._state_key(name))
        if raw is None:
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    async def _set_last(self, name: str, value: float) -> None:
        await self.db.set_state(self._state_key(name), value)

    async def _bump_poll_failures(self) -> int:
        key = self._state_key("poll_failures")
        raw = await self.db.get_state(key, 0)
        try:
            failures = int(raw) + 1
        except (TypeError, ValueError):
            failures = 1
        await self.db.set_state(key, failures)
        return failures

    def _sender(self) -> TelegramSender | None:
        return cast(
            "TelegramSender | None", getattr(self.publish, "sender", None)
        )

    async def _notify(self, text: str) -> None:
        sender = self._sender()
        if sender is None:
            return
        try:
            await sender.notify_owner(text)
        except Exception:
            logger.warning("could not notify owner", exc_info=True)
