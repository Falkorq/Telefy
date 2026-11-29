"""Job queue: claims, priority, completion, retry and cancellation."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spotify_bot.db import Database
from spotify_bot.models import Post, Track, TrackSource
from spotify_bot.queue import JobQueue


@pytest.fixture
def track_a() -> Track:
    return Track(spotify_id="sp", title="Track A", artist="Artist")


@pytest.fixture
def track_b() -> Track:
    return Track(spotify_id="sp-2", title="Track B", artist="Artist")


@pytest.fixture
def track_c() -> Track:
    return Track(spotify_id="sp-3", title="Track C", artist="Artist")


@pytest.fixture
async def queue(
    db: Database, track_a: Track, track_b: Track, track_c: Track
) -> JobQueue:
    for track in (track_a, track_b, track_c):
        await db.upsert_track(track)
        await db.upsert_source(
            TrackSource(
                spotify_id=track.spotify_id,
                collection_type="liked",
                collection_id="liked",
                collection_name="Избранное",
                position=1,
            )
        )
    return JobQueue(db)


@pytest.mark.asyncio
async def test_manual_has_priority(
    queue: JobQueue, db: Database, track_a: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)

    job_id = await queue.enqueue_manual(
        200, "sp", None, "file-1", raw_chat_id=200, raw_message_id=5
    )

    job = await queue.claim(200)
    assert job is not None
    assert job.id == job_id
    assert job.kind == "manual"
    assert job.priority == 100
    assert job.raw_message_id == 5
    assert await db.scalar("select count(*) from jobs") == 1


@pytest.mark.asyncio
async def test_claim_skips_scheduled_job_without_active_source(
    queue: JobQueue, db: Database, track_a: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    await db.execute("UPDATE track_sources SET active=0 WHERE spotify_id='sp'")

    assert await queue.claim(200) is None


@pytest.mark.asyncio
async def test_claim_is_atomic(queue: JobQueue, track_a: Track) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)

    first = await queue.claim(200)
    second = await queue.claim(200)

    assert first is not None
    assert second is None


@pytest.mark.asyncio
async def test_concurrent_claims_do_not_share_a_job(
    queue: JobQueue, track_a: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)

    results = await asyncio.gather(queue.claim(200), queue.claim(200))

    assert sum(1 for result in results if result is not None) == 1


@pytest.mark.asyncio
async def test_claim_orders_priority_then_order_key(
    db: Database, queue: JobQueue
) -> None:
    for order_key in (5, 1, 3):
        spotify_id = f"t-{order_key}"
        await db.upsert_track(Track(spotify_id=spotify_id, title=spotify_id, artist="A"))
        await db.upsert_source(
            TrackSource(
                spotify_id=spotify_id,
                collection_type="liked",
                collection_id="liked",
                collection_name="Избранное",
                position=1,
            )
        )
        await db.enqueue_job(
            channel_id=200,
            spotify_id=spotify_id,
            kind="backfill",
            order_key=order_key,
        )
    await db.upsert_track(Track(spotify_id="t-manual", title="Manual", artist="A"))
    await db.enqueue_job(
        channel_id=200,
        spotify_id="t-manual",
        kind="manual",
        priority=100,
        order_key=99,
    )

    claimed = [await queue.claim(200) for _ in range(4)]

    assert [job.order_key for job in claimed if job is not None] == [99, 1, 3, 5]


@pytest.mark.asyncio
async def test_claim_filters_by_kind(
    queue: JobQueue, track_a: Track, track_b: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    await queue.enqueue_scheduled(200, track_b, "steady", 2)

    steady = await queue.claim(200, kind="steady")
    assert steady is not None
    assert steady.kind == "steady"
    assert await queue.claim(200, kind="steady") is None
    backfill = await queue.claim(200, kind="backfill")
    assert backfill is not None
    assert backfill.kind == "backfill"


@pytest.mark.asyncio
async def test_claim_respects_available_at(
    db: Database, queue: JobQueue, track_a: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat(timespec="seconds")
    await db.execute("update jobs set available_at=?", (future,))
    assert await queue.claim(200) is None

    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
    await db.execute("update jobs set available_at=?", (past,))
    assert await queue.claim(200) is not None


@pytest.mark.asyncio
async def test_transaction_blocks_concurrent_writes(db: Database) -> None:
    inside = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        async with db.transaction():
            await db.set_state("inside", "1")
            inside.set()
            await release.wait()

    transaction_task = asyncio.create_task(holder())
    await inside.wait()
    outside_task = asyncio.create_task(db.set_state("outside", "1"))
    await asyncio.sleep(0)

    assert not outside_task.done()

    release.set()
    await transaction_task
    await outside_task
    assert await db.get_state("inside") == "1"
    assert await db.get_state("outside") == "1"


@pytest.mark.asyncio
async def test_complete_marks_done_and_inserts_post(
    queue: JobQueue, db: Database, track_a: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    job = await queue.claim(200)
    assert job is not None
    post = Post(
        channel_id=200,
        post_key="spotify:sp",
        spotify_id="sp",
        photo_message_id=10,
        audio_message_id=11,
    )

    await queue.complete(job.id, post)

    assert await db.scalar("select status from jobs where id=?", (job.id,)) == "done"
    assert await db.count_posts(200) == 1
    found = await db.get_post(200, spotify_id="sp")
    assert found is not None
    assert found.audio_message_id == 11


@pytest.mark.asyncio
async def test_complete_is_atomic_on_post_conflict(
    queue: JobQueue, db: Database, track_a: Track, track_b: Track
) -> None:
    await db.insert_post(
        Post(channel_id=200, post_key="spotify:sp", spotify_id="sp")
    )
    await queue.enqueue_scheduled(200, track_b, "backfill", 1)
    job = await queue.claim(200)
    assert job is not None
    duplicate = Post(
        channel_id=200,
        post_key="spotify:sp",
        spotify_id="sp",
        photo_message_id=20,
        audio_message_id=21,
    )

    with pytest.raises(sqlite3.IntegrityError):
        await queue.complete(job.id, duplicate)

    assert await db.scalar("select status from jobs where id=?", (job.id,)) == (
        "processing"
    )
    assert await db.count_posts(200) == 1


@pytest.mark.asyncio
async def test_fail_records_error_attempts_and_retry(
    queue: JobQueue, db: Database, track_a: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    job = await queue.claim(200)
    assert job is not None

    await queue.fail(job.id, "boom")

    row = await db.fetch_one("select * from jobs where id=?", (job.id,))
    assert row is not None
    assert row["status"] == "failed"
    assert row["attempts"] == 1
    assert row["last_error"] == "boom"
    assert row["available_at"] is not None
    assert await queue.claim(200) is None


@pytest.mark.asyncio
async def test_fail_can_mark_missing(
    queue: JobQueue, db: Database, track_a: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    job = await queue.claim(200)
    assert job is not None

    await queue.fail(job.id, "no audio", status="missing")

    row = await db.fetch_one("select status, available_at from jobs where id=?", (job.id,))
    assert row is not None
    assert row["status"] == "missing"
    available = datetime.fromisoformat(row["available_at"])
    assert available > datetime.now(UTC) + timedelta(hours=23)


@pytest.mark.asyncio
async def test_cancel_inactive_only_cancels_scheduled(
    queue: JobQueue, db: Database, track_a: Track, track_b: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    await queue.enqueue_scheduled(200, track_b, "steady", 2)
    manual_id = await queue.enqueue_manual(
        200, None, None, "file-x", raw_chat_id=200, raw_message_id=9
    )
    await db.execute("UPDATE track_sources SET active=0")

    cancelled = await queue.cancel_inactive(200)

    assert cancelled == 2
    statuses = {
        row["spotify_id"]: row["status"]
        for row in await db.fetch_all("select spotify_id, status from jobs")
        if row["spotify_id"] is not None
    }
    assert statuses == {"sp": "cancelled", "sp-2": "cancelled"}
    assert (
        await db.scalar("select status from jobs where id=?", (manual_id,))
    ) == "pending"


@pytest.mark.asyncio
async def test_cancel_inactive_keeps_tracks_with_active_sources(
    queue: JobQueue, db: Database, track_a: Track, track_b: Track
) -> None:
    await db.upsert_source(
        TrackSource(
            spotify_id="sp-2",
            collection_type="liked",
            collection_id="liked",
            collection_name="Избранное",
            position=1,
        )
    )
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    await queue.enqueue_scheduled(200, track_b, "steady", 2)
    await db.execute("UPDATE track_sources SET active=0 WHERE spotify_id='sp'")

    cancelled = await queue.cancel_inactive(200)

    assert cancelled == 1
    assert await db.scalar(
        "select status from jobs where spotify_id='sp-2'"
    ) == "pending"


@pytest.mark.asyncio
async def test_enqueue_scheduled_requeues_cancelled_job(
    queue: JobQueue, db: Database, track_a: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    await db.execute("UPDATE track_sources SET active=0")
    await queue.cancel_inactive(200)
    assert await db.scalar("select status from jobs") == "cancelled"

    await db.upsert_source(
        TrackSource(
            spotify_id="sp",
            collection_type="liked",
            collection_id="liked",
            collection_name="Избранное",
            position=1,
        )
    )
    await queue.enqueue_scheduled(200, track_a, "backfill", 2)

    row = await db.fetch_one("select status, kind, order_key from jobs")
    assert row == {"status": "pending", "kind": "backfill", "order_key": 2}
    assert await db.scalar("select count(*) from jobs") == 1


@pytest.mark.asyncio
async def test_enqueue_scheduled_skips_non_cancelled_job(
    queue: JobQueue, db: Database, track_a: Track
) -> None:
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    await queue.enqueue_scheduled(200, track_a, "steady", 2)

    row = await db.fetch_one("select status, kind, order_key, count(*) as n from jobs")
    assert row is not None
    assert row["n"] == 1
    assert row["kind"] == "backfill"
    assert row["order_key"] == 1


@pytest.mark.asyncio
async def test_enqueue_manual_dedupes_by_file_unique_id(
    queue: JobQueue, db: Database
) -> None:
    first = await queue.enqueue_manual(200, None, None, "file-1", 200, 5)
    second = await queue.enqueue_manual(200, None, None, "file-1", 200, 6)

    assert first == second
    row = await db.fetch_one("select priority, kind, raw_message_id, file_unique_id from jobs")
    assert row == {
        "priority": 100,
        "kind": "manual",
        "raw_message_id": 6,
        "file_unique_id": "file-1",
    }
    assert await db.scalar("select count(*) from jobs") == 1


@pytest.mark.asyncio
async def test_enqueue_manual_updates_file_path(
    queue: JobQueue, db: Database, tmp_path: Path
) -> None:
    path = tmp_path / "drop.mp3"

    job_id = await queue.enqueue_manual(200, None, path, "file-1", 200, 5)

    row = await db.fetch_one("select file_path from jobs where id=?", (job_id,))
    assert row == {"file_path": str(path)}
