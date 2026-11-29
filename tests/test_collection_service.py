"""CollectionService: owner-panel operations over DB, Spotify and polls."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from spotify_bot.config import Settings
from spotify_bot.control.contracts import ControlError, PlaylistError, SyncSummary
from spotify_bot.control.service import CollectionService
from spotify_bot.db import Database
from spotify_bot.models import Collection, Post, Track, TrackSource
from spotify_bot.spotify.client import PlaylistInfo, TrackSourceItem
from spotify_bot.spotify.poll import PollResult

PLAYLIST_ID = "37i9dQZF1DXcBWIGoYBM5M"


class FakeClient:
    def __init__(self) -> None:
        self.infos: dict[str, PlaylistInfo] = {}
        self.fail_ids: set[str] = set()
        self.items: list[TrackSourceItem] = []

    async def get_playlist(self, playlist_id: str) -> PlaylistInfo:
        if playlist_id in self.fail_ids:
            raise RuntimeError("playlist unavailable")
        info = self.infos.get(playlist_id)
        if info is not None:
            return info
        return PlaylistInfo(id=playlist_id, name=f"Playlist {playlist_id}")

    async def iter_liked(self) -> AsyncIterator[TrackSourceItem]:
        for item in list(self.items):
            if item.source.collection_type == "liked":
                yield item

    async def iter_playlist_tracks(
        self, playlist_id: str
    ) -> AsyncIterator[TrackSourceItem]:
        for item in list(self.items):
            if item.source.collection_id == playlist_id:
                yield item


class FakePoller:
    def __init__(self, result: PollResult) -> None:
        self.result = result
        self.calls: list[int] = []

    async def poll(self, channel_id: int) -> PollResult:
        self.calls.append(channel_id)
        return self.result


async def add_track_source(
    db: Database, spotify_id: str, collection_type: str = "playlist"
) -> None:
    await db.upsert_track(Track(spotify_id=spotify_id, title=spotify_id, artist="Artist"))
    await db.upsert_source(
        TrackSource(
            spotify_id=spotify_id,
            collection_type=collection_type,  # type: ignore[arg-type]
            collection_id="liked" if collection_type == "liked" else "pl-1",
            collection_name="Избранное" if collection_type == "liked" else "Mix",
        )
    )


@pytest.mark.asyncio
async def test_add_playlist_stores_metadata(db: Database, settings: Settings) -> None:
    client = FakeClient()
    client.infos[PLAYLIST_ID] = PlaylistInfo(
        id=PLAYLIST_ID,
        name="Road Trip",
        owner_name="Owner",
        image_url="https://i.scdn.co/image/x",
        track_count=12,
        url=f"https://open.spotify.com/playlist/{PLAYLIST_ID}",
    )
    service = CollectionService(db, settings, client)  # type: ignore[arg-type]

    result = await service.add_playlist(
        f"https://open.spotify.com/playlist/{PLAYLIST_ID}?si=abc", 200
    )

    assert result.id == PLAYLIST_ID
    assert result.kind == "playlist"
    assert result.name == "Road Trip"
    assert result.owner_name == "Owner"
    assert result.image_url == "https://i.scdn.co/image/x"
    assert result.track_count == 12
    assert result.enabled is True
    assert result.backfill_pending is True
    assert await db.get_collection(PLAYLIST_ID) == result


@pytest.mark.asyncio
async def test_add_playlist_rejects_bad_and_unavailable_links(
    db: Database, settings: Settings
) -> None:
    client = FakeClient()
    client.fail_ids.add(PLAYLIST_ID)
    service = CollectionService(db, settings, client)  # type: ignore[arg-type]

    with pytest.raises(PlaylistError):
        await service.add_playlist("https://open.spotify.com/track/abc", 200)
    with pytest.raises(PlaylistError):
        await service.add_playlist(
            f"https://open.spotify.com/playlist/{PLAYLIST_ID}", 200
        )

    assert await db.list_collections() == []


@pytest.mark.asyncio
async def test_add_playlist_rejects_unreadable_contents(
    db: Database, settings: Settings
) -> None:
    client = FakeClient()
    client.infos[PLAYLIST_ID] = PlaylistInfo(
        id=PLAYLIST_ID,
        name="Not Mine",
        contents_available=False,
    )
    service = CollectionService(db, settings, client)  # type: ignore[arg-type]

    with pytest.raises(PlaylistError, match="Development Mode"):
        await service.add_playlist(
            f"https://open.spotify.com/playlist/{PLAYLIST_ID}", 200
        )

    assert await db.get_collection(PLAYLIST_ID) is None


@pytest.mark.asyncio
async def test_bootstrap_seeds_liked(db: Database, settings: Settings) -> None:
    service = CollectionService(db, settings, FakeClient())  # type: ignore[arg-type]

    await service.bootstrap()

    liked = await db.get_collection("liked")
    assert liked is not None
    assert liked.kind == "liked"
    assert liked.enabled is True
    assert liked.backfill_pending is True


@pytest.mark.asyncio
async def test_toggle_collection_deactivates_and_cancels(
    db: Database, settings: Settings
) -> None:
    await db.upsert_collection(
        Collection(id="pl-1", kind="playlist", name="Mix", backfill_pending=False)
    )
    await add_track_source(db, "sp-1")
    await db.enqueue_job(channel_id=200, spotify_id="sp-1", kind="backfill")
    service = CollectionService(db, settings, FakeClient())  # type: ignore[arg-type]

    disabled = await service.toggle_collection("pl-1", False)

    assert disabled.enabled is False
    assert disabled.backfill_pending is False
    assert await db.scalar(
        "select active from track_sources where spotify_id='sp-1'"
    ) == 0
    assert await db.scalar(
        "select status from jobs where spotify_id='sp-1'"
    ) == "cancelled"

    enabled = await service.toggle_collection("pl-1", True)

    assert enabled.enabled is True
    assert enabled.backfill_pending is True


@pytest.mark.asyncio
async def test_toggle_collection_rejects_unknown(
    db: Database, settings: Settings
) -> None:
    service = CollectionService(db, settings, FakeClient())  # type: ignore[arg-type]

    with pytest.raises(ControlError):
        await service.toggle_collection("missing", True)


@pytest.mark.asyncio
async def test_remove_collection_keeps_history(
    db: Database, settings: Settings
) -> None:
    await db.upsert_collection(
        Collection(id="pl-1", kind="playlist", name="Mix", backfill_pending=False)
    )
    await add_track_source(db, "sp-1")
    await db.enqueue_job(channel_id=200, spotify_id="sp-1", kind="backfill")
    service = CollectionService(db, settings, FakeClient())  # type: ignore[arg-type]

    await service.remove_collection("pl-1")

    stored = await db.get_collection("pl-1")
    assert stored is not None
    assert stored.enabled is False
    assert await db.scalar(
        "select active from track_sources where spotify_id='sp-1'"
    ) == 0
    assert await db.scalar(
        "select status from jobs where spotify_id='sp-1'"
    ) == "cancelled"

    with pytest.raises(ControlError):
        await service.remove_collection("liked")
    with pytest.raises(ControlError):
        await service.remove_collection("missing")


@pytest.mark.asyncio
async def test_toggle_liked_delegates(db: Database, settings: Settings) -> None:
    service = CollectionService(db, settings, FakeClient())  # type: ignore[arg-type]

    disabled = await service.toggle_liked(False)
    assert disabled.id == "liked"
    assert disabled.enabled is False

    enabled = await service.toggle_liked(True)
    assert enabled.enabled is True
    assert enabled.backfill_pending is True


@pytest.mark.asyncio
async def test_dashboard_and_pause(db: Database, settings: Settings) -> None:
    await add_track_source(db, "sp-1", "liked")
    await db.insert_post(
        Post(channel_id=200, post_key="spotify:sp-1", spotify_id="sp-1")
    )
    await db.upsert_collection(
        Collection(id="pl-off", kind="playlist", name="Off", enabled=False)
    )
    service = CollectionService(db, settings, FakeClient())  # type: ignore[arg-type]

    dashboard = await service.dashboard(200)

    assert dashboard.active_channel_id == 200
    assert dashboard.prod_enabled is False
    assert dashboard.paused is False
    assert dashboard.posted == 1
    assert dashboard.total_tracks == 1
    assert [item.id for item in dashboard.collections] == ["liked", "pl-off"]
    assert dashboard.collections[1].enabled is False

    await service.set_paused(True)

    assert await db.get_state("control:paused") == "1"
    assert (await service.dashboard(200)).paused is True

    await service.set_paused(False)

    assert await db.get_state("control:paused") == "0"


@pytest.mark.asyncio
async def test_sync_maps_poll_result(db: Database, settings: Settings) -> None:
    poller = FakePoller(PollResult(added=2, updated=3, enqueued=4, cancelled=5))
    service = CollectionService(
        db,
        settings,
        FakeClient(),  # type: ignore[arg-type]
        poller=poller,  # type: ignore[arg-type]
    )

    result = await service.sync(200)

    assert result == SyncSummary(added=2, updated=3, enqueued=4, cancelled=5)
    assert poller.calls == [200]


@pytest.mark.asyncio
async def test_coverage_reports_top_five_missing(
    db: Database, settings: Settings
) -> None:
    for index in range(6):
        await add_track_source(db, f"sp-{index}", "liked")
        await db.execute(
            "update tracks set title=?, artist='Artist' where spotify_id=?",
            (f"Song {index}", f"sp-{index}"),
        )
    await db.insert_post(
        Post(channel_id=200, post_key="spotify:sp-0", spotify_id="sp-0")
    )
    service = CollectionService(db, settings, FakeClient())  # type: ignore[arg-type]

    summary = await service.coverage(200)

    assert summary.total == 6
    assert summary.covered == 0
    assert summary.percent == 0.0
    assert summary.posted == 1
    assert len(summary.missing) == 5
    assert summary.missing[0] == ("Artist — Song 0", "no files")
