"""Scheduler ticks, cadence, cleanup, backup and health endpoint."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from aiohttp.test_utils import TestClient, TestServer

from spotify_bot.config import Settings
from spotify_bot.db import Database
from spotify_bot.models import Job, ManualIngest, Post, Track, TrackSource, utcnow_iso
from spotify_bot.pause import PauseGate
from spotify_bot.queue import JobQueue
from spotify_bot.scheduler import Scheduler
from spotify_bot.telegram.health import HealthState, create_health_app

CHANNEL_ID = 200


def iso_at(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")


class FakePublish:
    """Records jobs and exposes the sender used by cleanup/poll alerts."""

    def __init__(self, sender: Any) -> None:
        self.sender = sender
        self.calls = 0
        self.kinds: list[str] = []
        self.jobs: list[Job] = []
        self.error: Exception | None = None

    async def publish_job(self, job: Job) -> Post:
        self.calls += 1
        self.kinds.append(job.kind)
        self.jobs.append(job)
        if self.error is not None:
            raise self.error
        return Post(channel_id=job.channel_id, post_key=f"test:{job.id}")


class FakePoller:
    def __init__(self) -> None:
        self.calls: list[int] = []
        self.error: Exception | None = None

    async def poll(self, channel_id: int) -> SimpleNamespace:
        self.calls.append(channel_id)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(added=0, updated=0, enqueued=0, cancelled=0)


class FakeAPScheduler:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.timezone = kwargs.get("timezone")
        self.jobs: list[dict[str, Any]] = []
        self.started = False
        self.shutdown_wait: bool | None = None

    def add_job(self, func: Any, trigger: str, **kwargs: Any) -> None:
        self.jobs.append(
            {"func": func.__name__, "trigger": trigger, **kwargs}
        )

    def start(self) -> None:
        self.started = True

    def shutdown(self, wait: bool = True) -> None:
        self.shutdown_wait = wait


@pytest.fixture
def publish(fake_sender: Any) -> FakePublish:
    return FakePublish(fake_sender)


@pytest.fixture
def poller() -> FakePoller:
    return FakePoller()


@pytest.fixture
def health() -> HealthState:
    return HealthState()


@pytest.fixture
def scheduler(
    db: Database,
    settings: Settings,
    publish: FakePublish,
    poller: FakePoller,
    health: HealthState,
    clock: Any,
) -> Scheduler:
    return Scheduler(
        db, JobQueue(db), publish, poller, settings, health, clock=clock
    )


async def add_job(
    db: Database,
    kind: str = "backfill",
    *,
    file_unique_id: str | None = None,
    spotify_id: str | None = None,
    status: str = "pending",
    updated_at: str | None = None,
    available_at: str | None = None,
    order_key: int = 0,
    raw_chat_id: int | None = None,
    raw_message_id: int | None = None,
) -> int:
    return await db.insert_job(
        Job(
            channel_id=CHANNEL_ID,
            kind=kind,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            spotify_id=spotify_id,
            file_unique_id=file_unique_id or f"{kind}-{uuid4().hex[:8]}",
            order_key=order_key,
            raw_chat_id=raw_chat_id,
            raw_message_id=raw_message_id,
            updated_at=updated_at or utcnow_iso(),
            available_at=available_at,
        )
    )


async def add_track_source(
    db: Database, spotify_id: str, *, active: bool = True
) -> None:
    await db.upsert_track(
        Track(
            spotify_id=spotify_id,
            title=f"Track {spotify_id}",
            artist="Artist",
        )
    )
    await db.upsert_source(
        TrackSource(
            spotify_id=spotify_id,
            collection_type="liked",
            collection_id="liked",
            collection_name="Избранное",
            position=1,
            active=active,
        )
    )


async def record_ingest(
    db: Database,
    *,
    ingest_key: str = "200:7",
    message_id: int = 7,
    file_unique_id: str = "u1",
    status: str = "queued",
    created_at: str,
) -> None:
    await db.record_manual_ingest(
        ManualIngest(
            ingest_key=ingest_key,
            channel_id=CHANNEL_ID,
            message_id=message_id,
            file_unique_id=file_unique_id,
            status=status,  # type: ignore[arg-type]
        )
    )
    await db.execute(
        "UPDATE manual_ingest SET created_at=? WHERE ingest_key=?",
        (created_at, ingest_key),
    )


@pytest.mark.asyncio
async def test_manual_bypasses_cadence(
    db: Database,
    scheduler: Scheduler,
    publish: FakePublish,
    clock: Any,
) -> None:
    now = str(clock.now)
    await db.set_state(f"last_backfill_at:{CHANNEL_ID}", now)
    await db.set_state(f"last_steady_at:{CHANNEL_ID}", now)
    await add_job(db, "manual")
    await add_job(db, "backfill")

    await scheduler.publish_tick()

    assert publish.kinds == ["manual"]


@pytest.mark.asyncio
async def test_backfill_respects_ten_minute_cadence(
    db: Database,
    scheduler: Scheduler,
    publish: FakePublish,
    clock: Any,
) -> None:
    await add_job(db, "backfill", order_key=1)
    await add_job(db, "backfill", order_key=2)

    await scheduler.publish_tick()
    assert publish.calls == 1
    assert float(await db.get_state(f"last_backfill_at:{CHANNEL_ID}")) == clock.now

    clock.advance(9 * 60)
    await scheduler.publish_tick()
    assert publish.calls == 1

    clock.advance(1 * 60)
    await scheduler.publish_tick()
    assert publish.calls == 2
    assert float(await db.get_state(f"last_backfill_at:{CHANNEL_ID}")) == clock.now


@pytest.mark.asyncio
async def test_batch_continues_after_job_failure(
    db: Database,
    settings: Settings,
    fake_sender: Any,
    poller: FakePoller,
    health: HealthState,
    clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "backfill_batch_size", 2)

    class FailFirst(FakePublish):
        async def publish_job(self, job: Job) -> Post:
            if self.calls == 0:
                self.calls += 1
                self.kinds.append(job.kind)
                raise RuntimeError("bad track")
            return await super().publish_job(job)

    publish = FailFirst(fake_sender)
    scheduler = Scheduler(
        db,
        JobQueue(db),
        publish,
        poller,
        settings,
        health,
        clock=clock,
    )
    await add_job(db, "backfill", order_key=1)
    await add_job(db, "backfill", order_key=2)

    await scheduler.publish_tick()

    assert publish.calls == 2
    assert publish.kinds == ["backfill", "backfill"]
    assert await db.get_state(f"last_backfill_at:{CHANNEL_ID}") is not None


@pytest.mark.asyncio
async def test_steady_waits_for_backfill_drain(
    db: Database,
    scheduler: Scheduler,
    publish: FakePublish,
    clock: Any,
) -> None:
    await add_job(db, "backfill", order_key=1)
    await add_job(db, "backfill", order_key=2)
    await add_job(db, "steady", order_key=3)
    clock.advance(3 * 3600)

    await scheduler.publish_tick()
    assert publish.kinds == ["backfill"]

    # Steady is due, but a second backfill is still pending: no steady post.
    clock.advance(60)
    await scheduler.publish_tick()
    assert publish.kinds == ["backfill"]

    clock.advance(9 * 60)
    await scheduler.publish_tick()
    assert publish.kinds == ["backfill", "backfill"]

    clock.advance(3 * 3600)
    await scheduler.publish_tick()
    assert publish.kinds == ["backfill", "backfill", "steady"]


@pytest.mark.asyncio
async def test_pause_blocks_publish_tick(
    db: Database, scheduler: Scheduler, publish: FakePublish
) -> None:
    await db.set_state("control:paused", "1")
    await scheduler.publish_tick()
    assert publish.calls == 0


@pytest.mark.asyncio
async def test_pause_mid_batch_stops_before_next_claim(
    db: Database,
    settings: Settings,
    fake_sender: Any,
    poller: FakePoller,
    health: HealthState,
    clock: Any,
) -> None:
    gate = PauseGate(db)

    class PausingPublish(FakePublish):
        async def publish_job(self, job: Job) -> Post:
            post = await super().publish_job(job)
            await gate.set_paused(True)
            return post

    publish = PausingPublish(fake_sender)
    scheduler = Scheduler(
        db,
        JobQueue(db),
        publish,
        poller,
        settings,
        health,
        clock=clock,
        pause_gate=gate,
    )
    await add_job(db, "backfill", order_key=1)
    await add_job(db, "backfill", order_key=2)

    await scheduler.publish_tick()

    assert publish.calls == 1
    assert await db.scalar(
        "SELECT count(*) FROM jobs WHERE status='pending'"
    ) == 1


@pytest.mark.asyncio
async def test_publish_tick_touches_health(
    db: Database,
    scheduler: Scheduler,
    health: HealthState,
    clock: Any,
) -> None:
    await scheduler.publish_tick()

    assert health.last_tick_at == clock.now
    assert health.last_error is None

    clock.advance(2)
    await scheduler.publish_tick()
    assert health.last_tick_at == clock.now


@pytest.mark.asyncio
async def test_poll_tick_records_state_and_touches_health(
    scheduler: Scheduler,
    poller: FakePoller,
    health: HealthState,
    db: Database,
    clock: Any,
) -> None:
    await scheduler.poll_tick()

    assert poller.calls == [CHANNEL_ID]
    assert float(await db.get_state(f"last_poll_at:{CHANNEL_ID}")) == clock.now
    assert health.last_tick_at == clock.now
    assert health.last_error is None


@pytest.mark.asyncio
async def test_poll_tick_dms_after_repeated_failures(
    scheduler: Scheduler,
    poller: FakePoller,
    publish: FakePublish,
    health: HealthState,
    db: Database,
) -> None:
    poller.error = RuntimeError("spotify down")

    await scheduler.poll_tick()
    await scheduler.poll_tick()
    await scheduler.poll_tick()

    assert poller.calls == [CHANNEL_ID, CHANNEL_ID, CHANNEL_ID]
    assert health.last_error is not None
    assert "spotify" in publish.sender.dm_text.lower()
    assert await db.get_state(f"last_poll_at:{CHANNEL_ID}") is None


@pytest.mark.asyncio
async def test_backup_tick_writes_backup_and_state(
    scheduler: Scheduler,
    settings: Settings,
    db: Database,
    health: HealthState,
    clock: Any,
) -> None:
    await scheduler.backup_tick()

    backups = list((settings.state_dir / "backup").glob("spotify-*.sqlite3"))
    assert len(backups) == 1
    assert float(await db.get_state("last_backup_at")) == clock.now
    assert health.last_tick_at == clock.now


@pytest.mark.asyncio
async def test_cleanup_deletes_orphan_photo(
    db: Database,
    scheduler: Scheduler,
    fake_sender: Any,
) -> None:
    await db.set_state("orphan_photo:7", "200:10")

    await scheduler.cleanup_tick()

    assert fake_sender.deleted == [(CHANNEL_ID, 10)]
    assert await db.get_state("orphan_photo:7") is None


@pytest.mark.asyncio
async def test_cleanup_resets_stale_processing_jobs(
    db: Database,
    scheduler: Scheduler,
    clock: Any,
) -> None:
    stale = await add_job(
        db,
        "steady",
        status="processing",
        updated_at=iso_at(clock.now - 700),
    )
    fresh = await add_job(
        db,
        "steady",
        status="processing",
        updated_at=iso_at(clock.now - 60),
    )

    await scheduler.cleanup_tick()

    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (stale,)) == "pending"
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (fresh,)) == "processing"


@pytest.mark.asyncio
async def test_cleanup_requeues_due_failed_and_missing_jobs(
    db: Database,
    scheduler: Scheduler,
    clock: Any,
) -> None:
    await add_track_source(db, "sp-due")
    due = await add_job(
        db,
        "steady",
        spotify_id="sp-due",
        status="failed",
        available_at=iso_at(clock.now - 10),
    )
    future = await add_job(
        db,
        "steady",
        status="missing",
        available_at=iso_at(clock.now + 86_400),
    )

    await scheduler.cleanup_tick()

    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (due,)) == "pending"
    assert await db.scalar("SELECT available_at FROM jobs WHERE id=?", (due,)) is None
    assert (
        await db.scalar("SELECT status FROM jobs WHERE id=?", (future,)) == "missing"
    )


@pytest.mark.asyncio
async def test_cleanup_does_not_requeue_removed_scheduled_job(
    db: Database,
    scheduler: Scheduler,
    clock: Any,
) -> None:
    await add_track_source(db, "sp-removed", active=False)
    failed = await add_job(
        db,
        "steady",
        spotify_id="sp-removed",
        status="failed",
        available_at=iso_at(clock.now - 10),
    )
    await add_track_source(db, "sp-removed-missing", active=False)
    missing = await add_job(
        db,
        "backfill",
        spotify_id="sp-removed-missing",
        status="missing",
        available_at=iso_at(clock.now - 10),
    )
    manual = await add_job(
        db,
        "manual",
        status="failed",
        available_at=iso_at(clock.now - 10),
        raw_chat_id=CHANNEL_ID,
        raw_message_id=7,
    )

    await scheduler.cleanup_tick()

    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (failed,)) == "cancelled"
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (missing,)) == "cancelled"
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (manual,)) == "pending"


@pytest.mark.asyncio
async def test_backfill_batch_size_publishes_multiple_per_tick(
    db: Database,
    scheduler: Scheduler,
    publish: FakePublish,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "backfill_batch_size", 3)
    for index in range(4):
        await add_job(db, "backfill", order_key=index)

    await scheduler.publish_tick()

    assert publish.kinds == ["backfill", "backfill", "backfill"]
    assert await db.get_state(f"last_backfill_at:{CHANNEL_ID}") is not None
    assert await db.scalar(
        "SELECT COUNT(*) FROM jobs WHERE status='pending'"
    ) == 1


@pytest.mark.asyncio
async def test_cleanup_deletes_old_tmp_files_only(
    settings: Settings,
    scheduler: Scheduler,
    clock: Any,
) -> None:
    tmp = settings.state_dir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    old = tmp / "thumb-old.jpg"
    recent = tmp / "thumb-new.jpg"
    old.write_bytes(b"old")
    recent.write_bytes(b"new")
    os.utime(old, (clock.now - 2 * 86_400, clock.now - 2 * 86_400))
    os.utime(recent, (clock.now - 60, clock.now - 60))

    await scheduler.cleanup_tick()

    assert not old.exists()
    assert recent.exists()


@pytest.mark.asyncio
async def test_cleanup_deletes_old_unreferenced_cards_only(
    db: Database,
    settings: Settings,
    scheduler: Scheduler,
    clock: Any,
) -> None:
    cards = settings.state_dir / "cards"
    cards.mkdir(parents=True, exist_ok=True)
    old_free = cards / "old-free.png"
    old_referenced = cards / "old-referenced.png"
    recent_free = cards / "recent-free.png"
    for path in (old_free, old_referenced, recent_free):
        path.write_bytes(b"card")
    old_time = clock.now - 31 * 24 * 60 * 60
    os.utime(old_free, (old_time, old_time))
    os.utime(old_referenced, (old_time, old_time))
    os.utime(recent_free, (clock.now - 60, clock.now - 60))
    await db.insert_post(
        Post(
            channel_id=CHANNEL_ID,
            post_key="file:old",
            file_unique_id="old",
            card_path=old_referenced,
        )
    )

    await scheduler.cleanup_tick()

    assert not old_free.exists()
    assert old_referenced.exists()
    assert recent_free.exists()


@pytest.mark.asyncio
async def test_reconcile_fails_stale_queued_ingest_without_job(
    db: Database,
    scheduler: Scheduler,
    publish: FakePublish,
    clock: Any,
) -> None:
    await record_ingest(db, created_at=iso_at(clock.now - 700))

    failed = await scheduler.reconcile_manual_ingests()

    assert failed == 1
    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "failed"
    )
    assert "перекинь" in publish.sender.dm_text.lower()


@pytest.mark.asyncio
async def test_reconcile_leaves_queued_ingest_with_pending_job(
    db: Database,
    scheduler: Scheduler,
    clock: Any,
) -> None:
    await record_ingest(db, created_at=iso_at(clock.now - 700))
    await add_job(
        db,
        "manual",
        file_unique_id="u1",
        raw_chat_id=CHANNEL_ID,
        raw_message_id=7,
    )

    failed = await scheduler.reconcile_manual_ingests()

    assert failed == 0
    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "queued"
    )


@pytest.mark.asyncio
async def test_reconcile_ignores_fresh_queued_ingest_and_is_idempotent(
    db: Database,
    scheduler: Scheduler,
    clock: Any,
) -> None:
    await record_ingest(db, created_at=iso_at(clock.now - 60))

    assert await scheduler.reconcile_manual_ingests() == 0
    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "queued"
    )

    await db.execute(
        "UPDATE manual_ingest SET created_at=? WHERE ingest_key='200:7'",
        (iso_at(clock.now - 700),),
    )
    assert await scheduler.reconcile_manual_ingests() == 1
    assert await scheduler.reconcile_manual_ingests() == 0


@pytest.mark.asyncio
async def test_cleanup_runs_manual_ingest_reconciliation(
    db: Database,
    scheduler: Scheduler,
    clock: Any,
) -> None:
    await record_ingest(db, created_at=iso_at(clock.now - 700))

    await scheduler.cleanup_tick()

    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "failed"
    )


@pytest.mark.asyncio
async def test_startup_recovery_resets_processing_and_cleans_orphans(
    db: Database,
    scheduler: Scheduler,
    fake_sender: Any,
    clock: Any,
) -> None:
    job = await add_job(
        db,
        "steady",
        status="processing",
        updated_at=iso_at(clock.now - 60),
    )
    await db.set_state("orphan_photo:7", "200:10")
    await record_ingest(db, created_at=iso_at(clock.now - 700))

    await scheduler.startup_recovery()

    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job,)) == "pending"
    assert fake_sender.deleted == [(CHANNEL_ID, 10)]
    assert await db.get_state("orphan_photo:7") is None
    assert (
        await db.scalar("SELECT status FROM manual_ingest WHERE ingest_key='200:7'")
        == "failed"
    )


@pytest.mark.asyncio
async def test_startup_recovery_removes_photo_stage_sending_state(
    db: Database,
    scheduler: Scheduler,
    fake_sender: Any,
    clock: Any,
) -> None:
    job = await add_job(
        db,
        "steady",
        status="processing",
        updated_at=iso_at(clock.now - 60),
    )
    await db.set_state(
        f"sending:{job}",
        '{"stage": "photo", "channel_id": 200, "photo_message_id": 10}',
    )
    await db.set_state(f"orphan_photo:{job}", "200:10")

    await scheduler.startup_recovery()

    assert fake_sender.deleted == [(CHANNEL_ID, 10)]
    assert await db.get_state(f"sending:{job}") is None
    assert await db.get_state(f"orphan_photo:{job}") is None
    assert await db.scalar("SELECT status FROM jobs WHERE id=?", (job,)) == "pending"


@pytest.mark.asyncio
async def test_cleanup_keeps_orphan_state_when_telegram_refuses_delete(
    db: Database,
    scheduler: Scheduler,
    fake_sender: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await db.set_state("orphan_photo:7", "200:10")

    async def refuse(channel_id: int, message_id: int) -> bool:
        return False

    monkeypatch.setattr(fake_sender, "delete_message", refuse)

    await scheduler.cleanup_tick()

    assert await db.get_state("orphan_photo:7") == "200:10"
    assert "200" in fake_sender.dm_text
    assert "10" in fake_sender.dm_text
    assert "вручную" in fake_sender.dm_text


@pytest.mark.asyncio
async def test_cleanup_does_not_delete_card_of_a_done_post(
    db: Database,
    scheduler: Scheduler,
    fake_sender: Any,
) -> None:
    job_id = await add_job(db, "manual", status="done", file_unique_id="u1")
    await db.insert_post(
        Post(
            channel_id=CHANNEL_ID,
            post_key="file:u1",
            file_unique_id="u1",
            photo_message_id=10,
            audio_message_id=11,
            posted_at=utcnow_iso(),
        )
    )
    await db.set_state(f"orphan_photo:{job_id}", "200:10")

    await scheduler.cleanup_tick()

    assert fake_sender.deleted == []
    assert await db.get_state(f"orphan_photo:{job_id}") is None


@pytest.mark.asyncio
async def test_failed_job_keeps_health_green(
    db: Database,
    scheduler: Scheduler,
    publish: FakePublish,
    health: HealthState,
    clock: Any,
) -> None:
    await add_job(db, "manual")
    publish.error = RuntimeError("send_audio failed")
    # /healthz uses wall-clock time; keep the fake scheduler clock fresh.
    clock.now = time.time()

    await scheduler.publish_tick()

    assert health.last_tick_at == clock.now
    assert health.last_error is None
    async with TestClient(TestServer(create_health_app(health))) as client:
        response = await client.get("/healthz")
        payload = await response.json()
    assert response.status == 200
    assert payload["ok"] is True


@pytest.mark.asyncio
async def test_fatal_tick_error_fails_health(
    db: Database,
    scheduler: Scheduler,
    health: HealthState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken_claim(channel_id: int, kind: str | None = None) -> Job | None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(scheduler.queue, "claim", broken_claim)

    await scheduler.publish_tick()

    assert health.last_error is not None
    async with TestClient(TestServer(create_health_app(health))) as client:
        response = await client.get("/healthz")
        payload = await response.json()
    assert response.status == 503
    assert payload["ok"] is False


@pytest.mark.asyncio
async def test_start_uses_expected_triggers_and_options(
    scheduler: Scheduler,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instances: list[FakeAPScheduler] = []

    def factory(*args: Any, **kwargs: Any) -> FakeAPScheduler:
        instance = FakeAPScheduler(*args, **kwargs)
        instances.append(instance)
        return instance

    monkeypatch.setattr("spotify_bot.scheduler.AsyncIOScheduler", factory)

    scheduler.start()

    assert len(instances) == 1
    aps = instances[0]
    assert aps.timezone == settings.tz
    assert aps.started is True
    jobs = {job["id"]: job for job in aps.jobs}
    assert set(jobs) == {
        "publish_tick",
        "poll_tick",
        "backup_tick",
        "cleanup_tick",
        "startup_recovery",
    }
    assert jobs["publish_tick"]["trigger"] == "interval"
    assert jobs["publish_tick"]["seconds"] == 60
    assert jobs["poll_tick"]["minutes"] == settings.spotify_poll_interval_min
    assert jobs["backup_tick"]["trigger"] == "cron"
    assert (jobs["backup_tick"]["hour"], jobs["backup_tick"]["minute"]) == (3, 30)
    assert (jobs["cleanup_tick"]["hour"], jobs["cleanup_tick"]["minute"]) == (4, 0)
    assert jobs["startup_recovery"]["trigger"] == "date"
    for job in jobs.values():
        assert job["max_instances"] == 1
        assert job["coalesce"] is True
        assert job["misfire_grace_time"] == 60

    scheduler.shutdown()
    assert aps.shutdown_wait is False
    assert scheduler._scheduler is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_healthz_ok_when_recent_tick() -> None:
    state = HealthState(last_tick_at=time.time())
    async with TestClient(TestServer(create_health_app(state))) as client:
        response = await client.get("/healthz")
        payload = await response.json()

    assert response.status == 200
    assert payload["ok"] is True
    assert payload["last_tick_at"] == state.last_tick_at


@pytest.mark.asyncio
async def test_healthz_stale_when_tick_is_old() -> None:
    state = HealthState(last_tick_at=time.time() - 301)
    async with TestClient(TestServer(create_health_app(state))) as client:
        response = await client.get("/healthz")
        payload = await response.json()

    assert response.status == 503
    assert payload["ok"] is False


@pytest.mark.asyncio
async def test_healthz_unhealthy_when_never_ticked() -> None:
    state = HealthState()
    async with TestClient(TestServer(create_health_app(state))) as client:
        response = await client.get("/healthz")
        payload = await response.json()

    assert response.status == 503
    assert payload["ok"] is False
    assert payload["last_tick_at"] is None


@pytest.mark.asyncio
async def test_healthz_unhealthy_when_fatal_error_is_set() -> None:
    state = HealthState(last_tick_at=time.time(), last_error="db corrupt")
    async with TestClient(TestServer(create_health_app(state))) as client:
        response = await client.get("/healthz")
        payload = await response.json()

    assert response.status == 503
    assert payload["ok"] is False
