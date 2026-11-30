"""Collections table, bootstrap and source-count helpers."""

from __future__ import annotations

from dataclasses import replace

import pytest

from spotify_bot.db import MIGRATION_1, MIGRATION_2, Database
from spotify_bot.models import Collection, Track, TrackSource


@pytest.mark.asyncio
async def test_migration_two_creates_collections_table(db: Database) -> None:
    assert await db.scalar("select max(version) from schema_version") == 6
    indexes = {
        row["name"] for row in await db.fetch_all("pragma index_list(collections)")
    }
    assert "idx_collections_enabled" in indexes


@pytest.mark.asyncio
async def test_migration_three_adds_revision_to_existing_database(tmp_path) -> None:
    db = Database(tmp_path / "v2.db")
    await db.connect()
    try:
        for version, script in ((1, MIGRATION_1), (2, MIGRATION_2)):
            for statement in script.split(";"):
                if statement.strip():
                    async with db.connection.execute(statement):
                        pass
            await db.connection.execute(
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES (?, '2024-01-01T00:00:00+00:00')",
                (version,),
            )
        await db.connection.execute(
            "INSERT INTO collections (id, kind, name, added_at) "
            "VALUES ('old', 'playlist', 'Old', '2024-01-01T00:00:00+00:00')"
        )
        await db.connection.commit()

        await db.migrate()

        assert await db.scalar("SELECT MAX(version) FROM schema_version") == 6
        assert await db.scalar(
            "SELECT revision FROM collections WHERE id='old'"
        ) == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_migration_repairs_version_four_without_storage(tmp_path) -> None:
    db = Database(tmp_path / "broken-v4.db")
    await db.connect()
    try:
        for statement in MIGRATION_1.split(";"):
            if statement.strip():
                async with db.connection.execute(statement):
                    pass
        for version in (1, 2, 3, 4):
            await db.connection.execute(
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES (?, '2024-01-01T00:00:00+00:00')",
                (version,),
            )
        await db.connection.commit()

        await db.migrate()

        assert await db.scalar("SELECT MAX(version) FROM schema_version") == 6
        tables = {
            row["name"]
            for row in await db.fetch_all(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {"match_reports", "match_reviews", "search_cache"} <= tables
        files = {row["name"] for row in await db.fetch_all("pragma table_info(files)")}
        assert "sample_rate" in files
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_bootstrap_deactivates_sources_missing_from_collections(
    db: Database,
) -> None:
    await db.upsert_track(Track(spotify_id="old", title="Old", artist="A"))
    await db.upsert_source(
        TrackSource(
            spotify_id="old",
            collection_type="playlist",
            collection_id="removed-pl",
            collection_name="Removed",
            position=1,
        )
    )
    await db.enqueue_job(channel_id=200, spotify_id="old", kind="backfill")

    await db.bootstrap_collections([])

    assert await db.scalar(
        "SELECT active FROM track_sources WHERE spotify_id='old'"
    ) == 0
    assert await db.scalar(
        "SELECT status FROM jobs WHERE spotify_id='old'"
    ) == "cancelled"


@pytest.mark.asyncio
async def test_collection_upsert_list_and_get(db: Database) -> None:
    base = Collection(
        id="pl-1",
        kind="playlist",
        name="Mix",
        enabled=True,
        backfill_pending=True,
        added_at="2024-01-01T00:00:00+00:00",
    )
    await db.upsert_collection(base)
    await db.upsert_collection(
        replace(
            base,
            name="Renamed",
            owner_name="Owner",
            image_url="https://i.scdn.co/image/x",
            track_count=42,
            enabled=False,
            backfill_pending=False,
            last_polled_at="2024-02-01T00:00:00+00:00",
        )
    )

    stored = await db.get_collection("pl-1")

    assert stored is not None
    assert stored.name == "Renamed"
    assert stored.owner_name == "Owner"
    assert stored.image_url == "https://i.scdn.co/image/x"
    assert stored.track_count == 42
    assert stored.enabled is False
    assert stored.backfill_pending is False
    assert stored.added_at == "2024-01-01T00:00:00+00:00"
    assert stored.last_polled_at == "2024-02-01T00:00:00+00:00"
    assert await db.list_collections() == [stored]
    assert await db.list_collections(enabled_only=True) == []
    assert await db.get_collection("missing") is None


@pytest.mark.asyncio
async def test_list_collections_puts_liked_first(db: Database) -> None:
    await db.upsert_collection(
        Collection(id="pl-1", kind="playlist", name="Mix", added_at="2024-01-01T00:00:00+00:00")
    )
    await db.upsert_collection(
        Collection(id="liked", kind="liked", name="Избранное", added_at="2024-02-01T00:00:00+00:00")
    )

    assert [item.id for item in await db.list_collections()] == ["liked", "pl-1"]


@pytest.mark.asyncio
async def test_collection_toggle_and_backfill_flags(db: Database) -> None:
    await db.upsert_collection(
        Collection(id="pl-1", kind="playlist", name="Mix", backfill_pending=False)
    )

    enabled = await db.set_collection_enabled("pl-1", True, backfill_pending=True)
    assert enabled is not None
    assert enabled.enabled is True
    assert enabled.backfill_pending is True

    await db.set_collection_backfill("pl-1", False)
    current = await db.get_collection("pl-1")
    assert current is not None
    assert current.backfill_pending is False

    disabled = await db.set_collection_enabled("pl-1", False, backfill_pending=False)
    assert disabled is not None
    assert disabled.enabled is False
    assert disabled.backfill_pending is False


@pytest.mark.asyncio
async def test_mark_collection_polled_clears_pending_and_error(db: Database) -> None:
    await db.upsert_collection(
        Collection(
            id="pl-1",
            kind="playlist",
            name="Placeholder",
            backfill_pending=True,
        )
    )
    await db.set_collection_error("pl-1", "boom")

    await db.mark_collection_polled(
        "pl-1",
        name="Real name",
        owner_name="Owner",
        image_url="https://i.scdn.co/image/x",
        track_count=7,
    )

    stored = await db.get_collection("pl-1")
    assert stored is not None
    assert stored.name == "Real name"
    assert stored.owner_name == "Owner"
    assert stored.image_url == "https://i.scdn.co/image/x"
    assert stored.track_count == 7
    assert stored.backfill_pending is False
    assert stored.last_error is None
    assert stored.last_polled_at is not None


@pytest.mark.asyncio
async def test_deactivate_collection_sources_and_counts(db: Database) -> None:
    await db.upsert_track(Track(spotify_id="sp-1", title="One", artist="A"))
    await db.upsert_track(Track(spotify_id="sp-2", title="Two", artist="A"))
    await db.upsert_source(
        TrackSource(
            spotify_id="sp-1",
            collection_type="liked",
            collection_id="liked",
            collection_name="Избранное",
        )
    )
    await db.upsert_source(
        TrackSource(
            spotify_id="sp-1",
            collection_type="playlist",
            collection_id="pl-1",
            collection_name="Mix",
        )
    )
    await db.upsert_source(
        TrackSource(
            spotify_id="sp-2",
            collection_type="playlist",
            collection_id="pl-1",
            collection_name="Mix",
        )
    )

    assert await db.count_active_tracks() == 2
    assert await db.count_collection_tracks("pl-1") == 2

    changed = await db.deactivate_collection_sources("pl-1")

    assert changed == 2
    assert await db.count_active_tracks() == 1
    assert await db.count_collection_tracks("pl-1") == 0
    assert await db.count_collection_tracks("liked") == 1


@pytest.mark.asyncio
async def test_bootstrap_seeds_liked_and_playlists_once(db: Database) -> None:
    assert await db.bootstrap_collections(["pl-1", "pl-2", "pl-1"]) is True

    assert await db.get_state("collections_bootstrapped") == "1"
    liked = await db.get_collection("liked")
    assert liked is not None
    assert liked.kind == "liked"
    assert liked.name == "Избранное"
    assert liked.enabled is True
    assert liked.backfill_pending is True
    playlists = [item for item in await db.list_collections() if item.kind == "playlist"]
    assert [item.id for item in playlists] == ["pl-1", "pl-2"]
    assert all(item.enabled and item.backfill_pending for item in playlists)

    # Removing a seeded playlist must not bring it back.
    await db.execute("delete from collections where id='pl-1'")
    assert await db.bootstrap_collections(["pl-1", "pl-2"]) is False
    assert await db.get_collection("pl-1") is None
    assert await db.get_collection("pl-2") is not None
