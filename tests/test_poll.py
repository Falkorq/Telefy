"""Polling: upserts, source deactivation and backfill/steady enqueueing."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from spotify_bot.config import Settings
from spotify_bot.db import Database
from spotify_bot.models import Post, Track, TrackSource
from spotify_bot.queue import JobQueue, order_key_for
from spotify_bot.spotify.client import PlaylistInfo, TrackSourceItem
from spotify_bot.spotify.poll import PollResult, SpotifyPoller


class FakeSpotifyClient:
    """Client double that serves a mutable list of source items."""

    def __init__(self, items: list[TrackSourceItem] | None = None) -> None:
        self.items = list(items or [])

    async def iter_liked(self) -> AsyncIterator[TrackSourceItem]:
        for item in list(self.items):
            if item.source.collection_type == "liked":
                yield item

    async def iter_playlist_tracks(
        self, playlist_id: str
    ) -> AsyncIterator[TrackSourceItem]:
        for item in list(self.items):
            if (
                item.source.collection_type == "playlist"
                and item.source.collection_id == playlist_id
            ):
                yield item

    async def get_playlist(self, playlist_id: str) -> PlaylistInfo:
        return PlaylistInfo(id=playlist_id, name=f"Playlist {playlist_id}")

    async def add_track(self, item: TrackSourceItem) -> None:
        self.items.append(item)

    async def remove_all_sources(self) -> None:
        self.items.clear()


def liked_item(
    spotify_id: str,
    position: int,
    added_at: str,
    *,
    title: str | None = None,
) -> TrackSourceItem:
    return TrackSourceItem(
        track=Track(
            spotify_id=spotify_id,
            title=title or f"Track {spotify_id}",
            artist="Artist",
        ),
        source=TrackSource(
            spotify_id=spotify_id,
            collection_type="liked",
            collection_id="liked",
            collection_name="Избранное",
            position=position,
            added_at=added_at,
        ),
    )


def playlist_item(
    spotify_id: str,
    playlist_id: str,
    position: int,
    added_at: str,
) -> TrackSourceItem:
    return TrackSourceItem(
        track=Track(spotify_id=spotify_id, title=f"Track {spotify_id}", artist="Artist"),
        source=TrackSource(
            spotify_id=spotify_id,
            collection_type="playlist",
            collection_id=playlist_id,
            collection_name="Mix",
            position=position,
            added_at=added_at,
        ),
    )


@pytest.fixture
def fake_client() -> FakeSpotifyClient:
    return FakeSpotifyClient(
        [
            liked_item("sp-1", 1, "2024-01-01T00:00:00+00:00"),
            liked_item("sp-2", 2, "2024-02-01T00:00:00+00:00"),
        ]
    )


@pytest.fixture
def new_track() -> TrackSourceItem:
    return liked_item("sp-3", 3, "2024-03-01T00:00:00+00:00")


@pytest.mark.asyncio
async def test_first_poll_enqueues_backfill(
    db: Database, fake_client: FakeSpotifyClient, settings: Settings
) -> None:
    poller = SpotifyPoller(db, fake_client, settings)

    result = await poller.poll(channel_id=200)

    assert result == PollResult(added=2, updated=0, enqueued=2, cancelled=0)
    rows = await db.fetch_all("select kind, status from jobs")
    assert {row["kind"] for row in rows} == {"backfill"}
    assert {row["status"] for row in rows} == {"pending"}
    assert await db.get_state("initial_sync_completed:200") == "1"
    assert await db.scalar("select count(*) from tracks") == 2
    assert await db.scalar("select count(*) from track_sources") == 2
    assert await db.scalar("select added_at from tracks where spotify_id='sp-1'") == (
        "2024-01-01T00:00:00+00:00"
    )
    order_keys = [
        row["order_key"]
        for row in await db.fetch_all("select order_key from jobs order by order_key")
    ]
    assert order_keys == [
        int(datetime(2024, 1, 1, tzinfo=UTC).timestamp()),
        int(datetime(2024, 2, 1, tzinfo=UTC).timestamp()),
    ]


@pytest.mark.asyncio
async def test_second_poll_enqueues_steady(
    db: Database,
    fake_client: FakeSpotifyClient,
    new_track: TrackSourceItem,
    settings: Settings,
) -> None:
    poller = SpotifyPoller(db, fake_client, settings)
    await poller.poll(200)
    await db.execute("update jobs set status='done'")
    await fake_client.add_track(new_track)

    result = await poller.poll(200)

    assert result.added == 1
    assert result.updated == 2
    assert result.enqueued == 1
    kinds = [
        row["kind"]
        for row in await db.fetch_all("select kind from jobs where status='pending'")
    ]
    assert kinds == ["steady"]


@pytest.mark.asyncio
async def test_initial_sync_state_requires_successful_enqueue(
    db: Database,
    fake_client: FakeSpotifyClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(**_kwargs: object) -> None:
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(db, "enqueue_job", boom)
    poller = SpotifyPoller(db, fake_client, settings)

    with pytest.raises(RuntimeError):
        await poller.poll(200)

    assert await db.get_state("initial_sync_completed:200") is None
    assert await db.scalar("select count(*) from jobs") == 0


@pytest.mark.asyncio
async def test_removed_sources_cancel_pending(
    db: Database, fake_client: FakeSpotifyClient, settings: Settings
) -> None:
    poller = SpotifyPoller(db, fake_client, settings)
    await poller.poll(200)
    assert await db.scalar("select count(*) from jobs where status='pending'") == 2
    await fake_client.remove_all_sources()

    result = await poller.poll(200)

    # Both tracks lost every source, so both pending backfill jobs are cancelled.
    assert result.cancelled == 2
    assert await db.scalar("select count(*) from jobs where status='cancelled'") == 2


@pytest.mark.asyncio
async def test_manual_jobs_survive_source_removal(
    db: Database, fake_client: FakeSpotifyClient, settings: Settings
) -> None:
    poller = SpotifyPoller(db, fake_client, settings)
    await poller.poll(200)
    queue = JobQueue(db)
    await queue.enqueue_manual(
        200, "sp-1", None, "file-1", raw_chat_id=200, raw_message_id=5
    )
    await fake_client.remove_all_sources()

    result = await poller.poll(200)

    # Only the sp-2 backfill job is cancelled; the manual job stays pending.
    assert result.cancelled == 1
    row = await db.fetch_one(
        "select kind, status from jobs where spotify_id='sp-1'"
    )
    assert row == {"kind": "manual", "status": "pending"}


@pytest.mark.asyncio
async def test_repeated_poll_is_idempotent(
    db: Database, fake_client: FakeSpotifyClient, settings: Settings
) -> None:
    poller = SpotifyPoller(db, fake_client, settings)
    await poller.poll(200)

    result = await poller.poll(200)

    assert result == PollResult(added=0, updated=2, enqueued=0, cancelled=0)
    assert await db.scalar("select count(*) from jobs") == 2


@pytest.mark.asyncio
async def test_published_tracks_are_not_enqueued(
    db: Database, fake_client: FakeSpotifyClient, settings: Settings
) -> None:
    await db.insert_post(
        Post(channel_id=200, post_key="spotify:sp-1", spotify_id="sp-1")
    )
    poller = SpotifyPoller(db, fake_client, settings)

    result = await poller.poll(200)

    assert result.enqueued == 1
    rows = await db.fetch_all("select spotify_id from jobs")
    assert [row["spotify_id"] for row in rows] == ["sp-2"]


@pytest.mark.asyncio
async def test_poll_fetches_configured_playlists(db: Database, settings: Settings) -> None:
    configured = settings.model_copy(update={"playlist_ids": "pl-1"})
    client = FakeSpotifyClient(
        [
            liked_item("sp-1", 1, "2024-01-01T00:00:00+00:00"),
            playlist_item("sp-2", "pl-1", 7, "2024-02-01T00:00:00+00:00"),
        ]
    )
    poller = SpotifyPoller(db, client, configured)

    result = await poller.poll(200)

    assert result.added == 2
    assert result.enqueued == 2
    row = await db.fetch_one(
        "select collection_type, collection_name, position from track_sources "
        "where spotify_id='sp-2'"
    )
    assert row == {
        "collection_type": "playlist",
        "collection_name": "Mix",
        "position": 7,
    }


@pytest.mark.asyncio
async def test_oldest_uses_earliest_added_at_across_sources(
    db: Database, settings: Settings
) -> None:
    configured = settings.model_copy(update={"playlist_ids": "pl-1"})
    client = FakeSpotifyClient(
        [
            liked_item("sp-shared", 1, "2019-01-01T00:00:00+00:00"),
            playlist_item("sp-shared", "pl-1", 1, "2024-06-01T00:00:00+00:00"),
            playlist_item("sp-playlist", "pl-1", 2, "2024-01-01T00:00:00+00:00"),
        ]
    )
    poller = SpotifyPoller(db, client, configured)

    result = await poller.poll(200)

    assert result.enqueued == 2
    assert await db.scalar(
        "select added_at from tracks where spotify_id='sp-shared'"
    ) == "2019-01-01T00:00:00+00:00"
    keys = {
        row["spotify_id"]: row["order_key"]
        for row in await db.fetch_all("select spotify_id, order_key from jobs")
    }
    assert keys["sp-shared"] < keys["sp-playlist"]


@pytest.mark.asyncio
async def test_poll_keeps_manual_sources_active(
    db: Database, fake_client: FakeSpotifyClient, settings: Settings
) -> None:
    manual_track = Track(spotify_id="manual-1", title="Manual", artist="Artist")
    await db.upsert_track(manual_track)
    await db.upsert_source(
        TrackSource(
            spotify_id="manual-1",
            collection_type="manual",
            collection_id="200",
            collection_name="Из канала",
        )
    )

    await SpotifyPoller(db, fake_client, settings).poll(200)

    assert await db.scalar(
        "select active from track_sources where spotify_id='manual-1'"
    ) == 1
    assert await db.scalar(
        "select count(*) from jobs where spotify_id='manual-1'"
    ) == 0


@pytest.mark.asyncio
async def test_deactivate_missing_sources(db: Database) -> None:
    track = Track(spotify_id="sp-1", title="A", artist="Artist")
    await db.upsert_track(track)
    for collection_type, collection_id in (
        ("liked", "liked"),
        ("playlist", "pl-1"),
        ("manual", "200"),
    ):
        await db.upsert_source(
            TrackSource(
                spotify_id="sp-1",
                collection_type=collection_type,
                collection_id=collection_id,
                collection_name=collection_id,
            )
        )

    changed = await db.deactivate_missing_sources(
        200, {("sp-1", "liked", "liked")}
    )

    assert changed == 1
    rows = {
        (row["collection_type"], row["active"])
        for row in await db.fetch_all("select collection_type, active from track_sources")
    }
    assert rows == {("liked", 1), ("playlist", 0), ("manual", 1)}


@pytest.mark.asyncio
async def test_active_tracks_without_post(db: Database) -> None:
    for spotify_id in ("sp-1", "sp-2"):
        await db.upsert_track(Track(spotify_id=spotify_id, title=spotify_id, artist="A"))
        await db.upsert_source(
            TrackSource(
                spotify_id=spotify_id,
                collection_type="liked",
                collection_id="liked",
                collection_name="Избранное",
            )
        )
    await db.insert_post(
        Post(channel_id=200, post_key="spotify:sp-1", spotify_id="sp-1")
    )

    tracks = await db.active_tracks_without_post(200)

    assert [track.spotify_id for track in tracks] == ["sp-2"]
    other_channel = await db.active_tracks_without_post(100)
    assert [track.spotify_id for track in other_channel] == ["sp-1", "sp-2"]


def test_order_key_modes() -> None:
    track = Track(spotify_id="sp-1", added_at="2024-01-02T03:04:05+00:00")
    source = TrackSource(
        spotify_id="sp-1",
        collection_type="playlist",
        collection_id="pl-1",
        collection_name="Mix",
        position=7,
    )
    seconds = int(datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp())

    assert order_key_for(track, source, "oldest") == seconds
    assert order_key_for(track, source, "newest") == -seconds
    assert order_key_for(track, source, "playlist") == 7


def test_order_key_missing_added_at_uses_now() -> None:
    before = int(datetime.now(UTC).timestamp())

    value = order_key_for(Track(spotify_id="sp-1"), None, "oldest")

    after = int(datetime.now(UTC).timestamp())
    assert before <= value <= after
