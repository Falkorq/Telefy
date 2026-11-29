"""Polling: upserts, source deactivation and backfill/steady enqueueing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from spotify_bot.config import Settings
from spotify_bot.db import Database
from spotify_bot.models import Collection, Post, Track, TrackSource
from spotify_bot.queue import JobQueue, order_key_for
from spotify_bot.spotify.client import PlaylistInfo, TrackSourceItem
from spotify_bot.spotify.poll import PollResult, SpotifyPoller


class FakeSpotifyClient:
    """Client double that serves a mutable list of source items."""

    def __init__(self, items: list[TrackSourceItem] | None = None) -> None:
        self.items = list(items or [])
        self.fail_playlists: set[str] = set()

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
        if playlist_id in self.fail_playlists:
            raise RuntimeError(f"playlist {playlist_id} unavailable")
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


@pytest.mark.asyncio
async def test_poll_bootstraps_collections_and_updates_metadata(
    db: Database, settings: Settings
) -> None:
    configured = settings.model_copy(update={"playlist_ids": "pl-1"})
    client = FakeSpotifyClient(
        [
            liked_item("sp-1", 1, "2024-01-01T00:00:00+00:00"),
            playlist_item("sp-2", "pl-1", 7, "2024-02-01T00:00:00+00:00"),
        ]
    )

    await SpotifyPoller(db, client, configured).poll(200)

    liked = await db.get_collection("liked")
    playlist = await db.get_collection("pl-1")
    assert liked is not None and playlist is not None
    assert liked.enabled is True
    assert liked.backfill_pending is False
    assert liked.track_count == 1
    assert liked.last_polled_at is not None
    assert playlist.kind == "playlist"
    assert playlist.name == "Playlist pl-1"
    assert playlist.track_count == 1
    assert playlist.backfill_pending is False
    assert playlist.last_polled_at is not None
    assert await db.get_state("collections_bootstrapped") == "1"


@pytest.mark.asyncio
async def test_new_playlist_backfills_then_steady(
    db: Database, fake_client: FakeSpotifyClient, settings: Settings
) -> None:
    poller = SpotifyPoller(db, fake_client, settings)
    await poller.poll(200)
    await db.execute("update jobs set status='done'")

    await db.upsert_collection(
        Collection(
            id="pl-new",
            kind="playlist",
            name="Плейлист",
            backfill_pending=True,
        )
    )
    await fake_client.add_track(
        playlist_item("sp-new", "pl-new", 1, "2024-05-01T00:00:00+00:00")
    )

    result = await poller.poll(200)

    assert result.added == 1
    row = await db.fetch_one("select kind from jobs where spotify_id='sp-new'")
    assert row == {"kind": "backfill"}
    stored = await db.get_collection("pl-new")
    assert stored is not None
    assert stored.backfill_pending is False

    await db.execute("update jobs set status='done'")
    await fake_client.add_track(
        playlist_item("sp-newer", "pl-new", 2, "2024-06-01T00:00:00+00:00")
    )

    await poller.poll(200)

    row = await db.fetch_one("select kind from jobs where spotify_id='sp-newer'")
    assert row == {"kind": "steady"}


@pytest.mark.asyncio
async def test_disabled_collection_is_not_fetched(
    db: Database, settings: Settings
) -> None:
    configured = settings.model_copy(update={"playlist_ids": "pl-1"})
    client = FakeSpotifyClient(
        [
            liked_item("sp-1", 1, "2024-01-01T00:00:00+00:00"),
            playlist_item("sp-2", "pl-1", 1, "2024-02-01T00:00:00+00:00"),
        ]
    )
    poller = SpotifyPoller(db, client, configured)
    await poller.poll(200)
    await db.set_collection_enabled("pl-1", False, backfill_pending=False)
    await db.deactivate_collection_sources("pl-1")
    await client.add_track(
        playlist_item("sp-3", "pl-1", 2, "2024-03-01T00:00:00+00:00")
    )

    result = await poller.poll(200)

    assert result.added == 0
    stored = await db.get_collection("pl-1")
    assert stored is not None
    assert stored.enabled is False
    assert await db.scalar(
        "select count(*) from tracks where spotify_id='sp-3'"
    ) == 0
    assert await db.scalar(
        "select active from track_sources where spotify_id='sp-2'"
    ) == 0
    assert await db.scalar(
        "select count(*) from jobs where spotify_id='sp-2' and status='cancelled'"
    ) == 1


@pytest.mark.asyncio
async def test_failed_playlist_records_error_and_keeps_other_sources(
    db: Database, settings: Settings
) -> None:
    configured = settings.model_copy(update={"playlist_ids": "pl-1"})
    client = FakeSpotifyClient(
        [
            liked_item("sp-1", 1, "2024-01-01T00:00:00+00:00"),
            playlist_item("sp-2", "pl-1", 1, "2024-02-01T00:00:00+00:00"),
        ]
    )
    client.fail_playlists.add("pl-1")
    poller = SpotifyPoller(db, client, configured)

    result = await poller.poll(200)

    assert result.added == 1
    assert [failure.collection_id for failure in result.failures] == ["pl-1"]
    failed = await db.get_collection("pl-1")
    assert failed is not None
    assert failed.last_error is not None
    assert "unavailable" in failed.last_error
    assert failed.backfill_pending is True
    assert failed.last_polled_at is None
    liked = await db.get_collection("liked")
    assert liked is not None
    assert liked.last_error is None
    assert liked.backfill_pending is False


@pytest.mark.asyncio
async def test_partial_playlist_fetch_is_discarded_entirely(
    db: Database, settings: Settings
) -> None:
    configured = settings.model_copy(update={"playlist_ids": "pl-1"})

    class PartialClient(FakeSpotifyClient):
        async def iter_playlist_tracks(
            self, playlist_id: str
        ) -> AsyncIterator[TrackSourceItem]:
            yield playlist_item(
                "sp-partial", playlist_id, 1, "2024-01-01T00:00:00+00:00"
            )
            raise RuntimeError("page 2 failed")

    client = PartialClient([])
    poller = SpotifyPoller(db, client, configured)

    result = await poller.poll(200)

    assert result.added == 0
    assert [failure.collection_id for failure in result.failures] == ["pl-1"]
    assert await db.scalar(
        "select count(*) from tracks where spotify_id='sp-partial'"
    ) == 0
    stored = await db.get_collection("pl-1")
    assert stored is not None
    assert stored.backfill_pending is True
    assert stored.last_error is not None
    assert "page 2 failed" in stored.last_error


@pytest.mark.asyncio
async def test_failed_refetch_keeps_previous_snapshot(
    db: Database, settings: Settings
) -> None:
    configured = settings.model_copy(update={"playlist_ids": "pl-1"})
    client = FakeSpotifyClient(
        [playlist_item("sp-1", "pl-1", 1, "2024-01-01T00:00:00+00:00")]
    )
    poller = SpotifyPoller(db, client, configured)
    await poller.poll(200)
    await db.set_collection_enabled("liked", False, backfill_pending=False)
    await db.deactivate_collection_sources("liked")

    client.fail_playlists.add("pl-1")
    client.items.append(
        playlist_item("sp-2", "pl-1", 2, "2024-02-01T00:00:00+00:00")
    )

    with pytest.raises(RuntimeError, match="unavailable"):
        await poller.poll(200)

    assert await db.scalar(
        "select active from track_sources where spotify_id='sp-1'"
    ) == 1
    assert await db.scalar(
        "select count(*) from tracks where spotify_id='sp-2'"
    ) == 0
    stored = await db.get_collection("pl-1")
    assert stored is not None
    assert stored.last_error is not None
    assert "unavailable" in stored.last_error


@pytest.mark.asyncio
async def test_liked_toggle_stops_and_restarts_its_poll(
    db: Database, fake_client: FakeSpotifyClient, settings: Settings
) -> None:
    poller = SpotifyPoller(db, fake_client, settings)
    await poller.poll(200)
    await db.execute("update jobs set status='done'")
    await db.set_collection_enabled("liked", False, backfill_pending=False)
    await db.deactivate_collection_sources("liked")
    await fake_client.add_track(
        liked_item("sp-liked-new", 3, "2024-07-01T00:00:00+00:00")
    )

    await poller.poll(200)
    assert await db.scalar(
        "select count(*) from tracks where spotify_id='sp-liked-new'"
    ) == 0

    await db.set_collection_enabled("liked", True, backfill_pending=True)
    await poller.poll(200)

    row = await db.fetch_one(
        "select kind from jobs where spotify_id='sp-liked-new'"
    )
    assert row == {"kind": "backfill"}


class BlockingClient(FakeSpotifyClient):
    """Client that keeps the first poll inside ``iter_liked``."""

    def __init__(self, items: list[TrackSourceItem]) -> None:
        super().__init__(items)
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.active = 0
        self.max_active = 0

    async def iter_liked(self) -> AsyncIterator[TrackSourceItem]:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.started.set()
        try:
            await self.release.wait()
            async for item in super().iter_liked():
                yield item
        finally:
            self.active -= 1


@pytest.mark.asyncio
async def test_poll_lock_serializes_sync_and_scheduler(
    db: Database, settings: Settings
) -> None:
    client = BlockingClient([liked_item("sp-1", 1, "2024-01-01T00:00:00+00:00")])
    first = SpotifyPoller(db, client, settings)
    second = SpotifyPoller(db, client, settings)

    task_one = asyncio.create_task(first.poll(200))
    await client.started.wait()
    task_two = asyncio.create_task(second.poll(200))
    await asyncio.sleep(0.05)
    assert client.max_active == 1

    client.release.set()
    await asyncio.gather(task_one, task_two)

    assert client.max_active == 1
    assert await db.scalar("select count(*) from jobs") == 1


class BlockingPlaylistClient(FakeSpotifyClient):
    """Client that pauses a playlist poll before returning any item."""

    def __init__(self, items: list[TrackSourceItem]) -> None:
        super().__init__(items)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def get_playlist(self, playlist_id: str) -> PlaylistInfo:
        self.started.set()
        await self.release.wait()
        return await super().get_playlist(playlist_id)


@pytest.mark.asyncio
async def test_control_change_during_fetch_discards_stale_snapshot(
    db: Database, settings: Settings
) -> None:
    configured = settings.model_copy(update={"playlist_ids": "pl-1"})
    client = BlockingPlaylistClient(
        [playlist_item("sp-stale", "pl-1", 1, "2024-01-01T00:00:00+00:00")]
    )
    poller = SpotifyPoller(db, client, configured)

    task = asyncio.create_task(poller.poll(200))
    await client.started.wait()
    await db.set_collection_enabled("pl-1", False, backfill_pending=False)
    await db.deactivate_collection_sources("pl-1")
    await db.cancel_inactive_jobs(200)
    client.release.set()
    result = await task

    assert result.added == 0
    assert await db.scalar(
        "select count(*) from tracks where spotify_id='sp-stale'"
    ) == 0
    assert await db.scalar(
        "select count(*) from jobs where spotify_id='sp-stale'"
    ) == 0
    stored = await db.get_collection("pl-1")
    assert stored is not None and stored.enabled is False


@pytest.mark.asyncio
async def test_reenable_during_fetch_keeps_new_backfill_pending(
    db: Database, settings: Settings
) -> None:
    client = BlockingClient([liked_item("sp-1", 1, "2024-01-01T00:00:00+00:00")])
    poller = SpotifyPoller(db, client, settings)

    task = asyncio.create_task(poller.poll(200))
    await client.started.wait()
    await db.set_collection_enabled("liked", False, backfill_pending=False)
    await db.set_collection_enabled("liked", True, backfill_pending=True)
    client.release.set()
    result = await task

    assert result.added == 0
    liked = await db.get_collection("liked")
    assert liked is not None and liked.backfill_pending is True
    assert await db.scalar("select count(*) from jobs") == 0

    await poller.poll(200)
    row = await db.fetch_one("select kind from jobs where spotify_id='sp-1'")
    assert row == {"kind": "backfill"}
    liked = await db.get_collection("liked")
    assert liked is not None and liked.backfill_pending is False


@pytest.mark.asyncio
async def test_new_backfill_promotes_pending_steady_job(
    db: Database, fake_client: FakeSpotifyClient, settings: Settings
) -> None:
    poller = SpotifyPoller(db, fake_client, settings)
    await db.bootstrap_collections(settings.playlist_id_list)
    await db.set_collection_backfill("liked", False)
    await db.set_state("initial_sync_completed:200", "1")

    await poller.poll(200)
    row = await db.fetch_one("select kind from jobs where spotify_id='sp-1'")
    assert row == {"kind": "steady"}

    await db.upsert_collection(
        Collection(
            id="pl-new",
            kind="playlist",
            name="New",
            backfill_pending=True,
        )
    )
    await fake_client.add_track(
        playlist_item("sp-1", "pl-new", 1, "2024-01-01T00:00:00+00:00")
    )
    await poller.poll(200)

    rows = await db.fetch_all("select kind from jobs where spotify_id='sp-1'")
    assert rows == [{"kind": "backfill"}]
