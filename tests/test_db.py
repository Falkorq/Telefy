import os
import sqlite3
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from spotify_bot.db import MIGRATIONS, Database
from spotify_bot.models import (
    CandidateReport,
    ManualIngest,
    MatchReason,
    MatchReport,
    MatchReview,
    Post,
    TrackSource,
    utcnow_iso,
)


@pytest.mark.asyncio
async def test_migrate_creates_tables(tmp_path):
    db = Database(tmp_path / "test.db")
    await db.connect()
    await db.migrate()
    rows = await db.fetch_all("select name from sqlite_master where type='table'")
    names = {row["name"] for row in rows}
    assert {
        "tracks",
        "track_sources",
        "files",
        "jobs",
        "posts",
        "manual_ingest",
        "auth",
        "runtime_state",
        "schema_version",
        "collections",
        "match_reports",
        "match_reviews",
        "search_cache",
    } <= names
    assert await db.get_state("missing", "fallback") == "fallback"
    await db.close()


@pytest.mark.asyncio
async def test_schema_has_required_columns(db):
    tracks = {row["name"] for row in await db.fetch_all("pragma table_info(tracks)")}
    assert {"album_type", "total_tracks", "primary_source_id"} <= tracks

    files = {row["name"] for row in await db.fetch_all("pragma table_info(files)")}
    assert {"deleted_at", "matched_spotify_id", "created_at", "sample_rate"} <= files

    jobs = {row["name"] for row in await db.fetch_all("pragma table_info(jobs)")}
    assert {
        "raw_chat_id",
        "raw_message_id",
        "file_unique_id",
        "order_key",
        "available_at",
    } <= jobs

    posts = {row["name"] for row in await db.fetch_all("pragma table_info(posts)")}
    assert {"post_key", "photo_message_id", "audio_message_id"} <= posts

    ingests = {row["name"] for row in await db.fetch_all("pragma table_info(manual_ingest)")}
    assert {"ingest_key", "update_id", "file_unique_id", "status"} <= ingests

    collections = {
        row["name"] for row in await db.fetch_all("pragma table_info(collections)")
    }
    assert {
        "id",
        "kind",
        "name",
        "owner_name",
        "image_url",
        "track_count",
        "enabled",
        "backfill_pending",
        "added_at",
        "last_polled_at",
        "last_error",
    } <= collections


@pytest.mark.asyncio
async def test_sqlite_pragmas(db):
    assert (await db.scalar("pragma journal_mode")).lower() == "wal"
    assert await db.scalar("pragma busy_timeout") == 5000
    assert await db.scalar("pragma foreign_keys") == 1


@pytest.mark.asyncio
async def test_migrate_is_idempotent(db):
    await db.migrate()
    await db.migrate()
    assert await db.scalar("select count(*) from schema_version") == len(MIGRATIONS)


@pytest.mark.asyncio
async def test_match_report_roundtrip(db):
    now = utcnow_iso()
    report = MatchReport(
        spotify_id="sp-report",
        status="missing",
        reason_code=MatchReason.DURATION_MISMATCH,
        query="Artist - Song",
        attempted_sources=("local", "ytdlp"),
        candidates=(
            CandidateReport(
                video_id="abc123def45",
                title="Song",
                channel="Artist - Topic",
                duration_s=221.0,
                score=88.5,
                rejected="duration_mismatch",
                signals=("topic",),
            ),
        ),
        search_ms=120,
        download_ms=500,
        http_status=429,
        fingerprint="ytmatch-v1|test",
        created_at=now,
        updated_at=now,
    )

    await db.upsert_match_report(report)
    stored = await db.get_match_report("sp-report")

    assert stored is not None
    assert stored.reason_code is MatchReason.DURATION_MISMATCH
    assert stored.attempted_sources == ("local", "ytdlp")
    assert stored.candidates[0].signals == ("topic",)
    assert stored.http_status == 429
    listed = await db.list_match_reports(status="missing")
    assert [item.spotify_id for item in listed] == ["sp-report"]


@pytest.mark.asyncio
async def test_match_review_roundtrip_and_approval(db):
    review = await db.upsert_match_review(
        MatchReview(
            spotify_id="sp-review",
            video_id="abc123def45",
            url="https://www.youtube.com/watch?v=abc123def45",
            title="Song (Official Video)",
            channel="Artist",
            duration_s=197.0,
            score=66.1,
            reason_code="duration_mismatch",
        )
    )

    assert review.id is not None
    assert (await db.get_pending_review("sp-review")) is not None
    approved = await db.approve_match_review(review.id)
    assert approved is not None
    assert approved.status == "approved"
    assert (await db.get_pending_review("sp-review")) is None
    assert (await db.get_approved_review("sp-review")) is not None
    await db.mark_review_used(review.id)
    assert (await db.get_approved_review("sp-review")) is None


@pytest.mark.asyncio
async def test_repeated_review_upsert_keeps_owner_notification(db):
    review = await db.upsert_match_review(
        MatchReview(
            spotify_id="sp-review-notify",
            video_id="samevideo01",
            url="https://www.youtube.com/watch?v=samevideo01",
            title="Song",
        )
    )
    assert review.id is not None
    await db.mark_review_notified(review.id)

    same = await db.upsert_match_review(
        MatchReview(
            spotify_id="sp-review-notify",
            video_id="samevideo01",
            url="https://www.youtube.com/watch?v=samevideo01",
            title="Song",
        )
    )
    assert same.notified_at is not None

    changed = await db.upsert_match_review(
        MatchReview(
            spotify_id="sp-review-notify",
            video_id="newvideo002",
            url="https://www.youtube.com/watch?v=newvideo002",
            title="Song (other upload)",
        )
    )
    assert changed.notified_at is None


@pytest.mark.asyncio
async def test_state_roundtrip(db):
    await db.set_state("last_poll_at", "2026-11-29T10:00:00+00:00")
    assert await db.get_state("last_poll_at") == "2026-11-29T10:00:00+00:00"
    await db.set_state("last_poll_at", "2026-11-29T10:15:00+00:00")
    assert await db.get_state("last_poll_at") == "2026-11-29T10:15:00+00:00"
    assert await db.get_state("unknown", 42) == 42


@pytest.mark.asyncio
async def test_track_and_source_upserts(db, track):
    await db.upsert_track(track)
    await db.upsert_track(replace(track, title="Renamed"))
    assert await db.scalar("select count(*) from tracks") == 1

    source = TrackSource(
        spotify_id=track.spotify_id,
        collection_type="playlist",
        collection_id="playlist-1",
        collection_name="Old name",
        position=3,
        added_at="2024-01-02T03:04:05+00:00",
    )
    await db.upsert_source(source)
    await db.upsert_source(replace(source, collection_name="New name", position=4))
    assert await db.scalar("select count(*) from track_sources") == 1

    primary = await db.get_primary_source(track.spotify_id)
    assert primary is not None
    assert primary.collection_name == "New name"
    assert primary.position == 4

    await db.upsert_source(
        replace(
            source,
            collection_type="manual",
            collection_id="200",
            collection_name="From channel",
            position=None,
        )
    )
    primary = await db.get_primary_source(track.spotify_id)
    assert primary is not None
    assert primary.collection_type == "manual"


@pytest.mark.asyncio
async def test_track_added_at_keeps_earliest_date(db, track):
    await db.upsert_track(replace(track, added_at="2024-06-01T00:00:00+00:00"))
    await db.upsert_track(replace(track, added_at="2019-01-01T00:00:00+00:00"))
    assert await db.scalar("select added_at from tracks") == (
        "2019-01-01T00:00:00+00:00"
    )

    await db.upsert_track(replace(track, added_at="2025-01-01T00:00:00+00:00"))
    await db.upsert_track(replace(track, added_at=None))
    assert await db.scalar("select added_at from tracks") == (
        "2019-01-01T00:00:00+00:00"
    )


@pytest.mark.asyncio
async def test_get_active_tracks_excludes_inactive_sources(db, track):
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
    tracks = await db.get_active_tracks(200)
    assert [item.spotify_id for item in tracks] == [track.spotify_id]
    assert tracks[0].album_type == "album"

    await db.execute("update track_sources set active=0")
    assert await db.get_active_tracks(200) == []


@pytest.mark.asyncio
async def test_get_primary_source_skips_inactive_sources(db, track):
    await db.upsert_track(track)
    await db.upsert_source(
        TrackSource(
            spotify_id=track.spotify_id,
            collection_type="playlist",
            collection_id="playlist-1",
            collection_name="Old playlist",
            position=3,
        )
    )
    playlist_id = await db.scalar("select id from track_sources")
    await db.execute(
        "update track_sources set active=0 where id=?", (playlist_id,)
    )
    await db.execute(
        "update tracks set primary_source_id=? where spotify_id=?",
        (playlist_id, track.spotify_id),
    )

    assert await db.get_primary_source(track.spotify_id) is None

    await db.upsert_source(
        TrackSource(
            spotify_id=track.spotify_id,
            collection_type="liked",
            collection_id="liked",
            collection_name="Избранное",
            position=1,
        )
    )
    primary = await db.get_primary_source(track.spotify_id)
    assert primary is not None
    assert primary.collection_type == "liked"


@pytest.mark.skipif(
    os.name == "nt", reason="POSIX permission bits are not meaningful on Windows"
)
@pytest.mark.asyncio
async def test_database_and_state_dir_are_owner_only(db, settings):
    await db.execute(
        "insert into runtime_state (key, value, updated_at) values (?, ?, ?)",
        ("probe", "1", "2026-11-29T00:00:00+00:00"),
    )

    assert stat.S_IMODE(settings.state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(db.path.stat().st_mode) == 0o600
    for suffix in ("-wal", "-shm"):
        path = Path(f"{db.path}{suffix}")
        if path.exists():
            assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_file_upsert_and_listing(db, track, audio_file):
    await db.upsert_track(track)
    file = replace(audio_file, matched_spotify_id=track.spotify_id)
    await db.upsert_file(file)
    await db.upsert_file(replace(file, bitrate=256_000))
    files = await db.get_files()
    assert len(files) == 1
    assert files[0].path == file.path
    assert files[0].bitrate == 256_000
    assert files[0].deleted_at is None


@pytest.mark.asyncio
async def test_manual_ingest_is_recorded_once(db):
    ingest = ManualIngest(
        ingest_key="200:7",
        channel_id=200,
        message_id=7,
        update_id=1,
        file_unique_id="file-1",
        status="queued",
    )
    assert await db.record_manual_ingest(ingest) is True
    assert await db.record_manual_ingest(ingest) is False
    assert (
        await db.record_manual_ingest(
            replace(ingest, ingest_key="200:7-retry")
        )
        is False
    )
    assert await db.scalar("select count(*) from manual_ingest") == 1


@pytest.mark.asyncio
async def test_posts_are_deduped_per_channel(db):
    post = Post(
        channel_id=200,
        post_key="spotify:sp-1",
        spotify_id="sp-1",
        file_unique_id="file-1",
        photo_message_id=10,
        audio_message_id=11,
    )
    await db.insert_post(post)
    assert await db.count_posts(200) == 1
    assert await db.count_posts(100) == 0

    found = await db.get_post(200, spotify_id="sp-1")
    assert found is not None
    assert found.post_key == "spotify:sp-1"
    assert found.photo_message_id == 10

    found = await db.get_post(200, file_unique_id="file-1")
    assert found is not None
    assert found.spotify_id == "sp-1"

    await db.insert_post(
        Post(channel_id=100, post_key="spotify:sp-1", spotify_id="sp-1")
    )
    assert await db.count_posts(100) == 1

    with pytest.raises(sqlite3.IntegrityError):
        await db.insert_post(
            Post(channel_id=200, post_key="spotify:other", spotify_id="sp-1")
        )
    with pytest.raises(sqlite3.IntegrityError):
        await db.insert_post(
            Post(channel_id=200, post_key="file:file-1", file_unique_id="file-1")
        )


@pytest.mark.asyncio
async def test_get_post_matches_either_key(db):
    await db.insert_post(
        Post(
            channel_id=200,
            post_key="file:file-1",
            file_unique_id="file-1",
        )
    )
    found = await db.get_post(200, spotify_id="other", file_unique_id="file-1")
    assert found is not None
    assert found.post_key == "file:file-1"
    assert await db.get_post(100, file_unique_id="file-1") is None


@pytest.mark.asyncio
async def test_foreign_keys_are_enforced(db):
    with pytest.raises(sqlite3.IntegrityError):
        await db.execute(
            "insert into track_sources (spotify_id, collection_type, collection_name)"
            " values ('missing', 'liked', 'Избранное')"
        )
