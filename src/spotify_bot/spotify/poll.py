"""Spotify polling: upsert the library and enqueue backfill/steady jobs."""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..config import Settings
from ..db import Database, SourceKey
from ..models import JobKind, Track, TrackSource
from ..queue import order_key_for
from .client import SpotifyClient, TrackSourceItem


@dataclass(frozen=True)
class PollResult:
    """Summary of one poll cycle."""

    added: int
    updated: int
    enqueued: int
    cancelled: int


def _source_rank(source: TrackSource) -> int:
    if source.collection_type == "manual":
        return 0
    if source.collection_type == "liked":
        return 1
    return 2


class SpotifyPoller:
    """Fetch liked songs and playlists, then enqueue unpublished tracks."""

    def __init__(self, db: Database, client: SpotifyClient, settings: Settings) -> None:
        self.db = db
        self.client = client
        self.settings = settings

    async def poll(self, channel_id: int) -> PollResult:
        existing = {
            row["spotify_id"]
            for row in await self.db.fetch_all("SELECT spotify_id FROM tracks")
        }
        seen: set[SourceKey] = set()
        seen_tracks: set[str] = set()
        sources: dict[str, TrackSource] = {}

        async for item in self.client.iter_liked():
            await self._ingest(item, seen, seen_tracks, sources)
        for playlist_id in self.settings.playlist_id_list:
            async for item in self.client.iter_playlist_tracks(playlist_id):
                await self._ingest(item, seen, seen_tracks, sources)

        added = len(seen_tracks - existing)
        updated = len(seen_tracks & existing)

        await self.db.deactivate_missing_sources(channel_id, seen)
        cancelled = await self.db.cancel_inactive_jobs(channel_id)

        state_key = f"initial_sync_completed:{channel_id}"
        completed = await self.db.get_state(state_key) == "1"
        kind: JobKind = "steady" if completed else "backfill"

        enqueued = 0
        tracks = await self.db.active_tracks_without_post(channel_id)
        async with self.db.transaction():
            for track in tracks:
                # Manual-only tracks are driven by their manual job, not by
                # backfill/steady scheduling.
                source = sources.get(track.spotify_id)
                if source is None:
                    continue
                job_id = await self.db.enqueue_job(
                    channel_id=channel_id,
                    spotify_id=track.spotify_id,
                    kind=kind,
                    order_key=order_key_for(
                        track, source, self.settings.backfill_order
                    ),
                )
                if job_id is not None:
                    enqueued += 1
            await self.db.set_state(state_key, "1")

        return PollResult(
            added=added,
            updated=updated,
            enqueued=enqueued,
            cancelled=cancelled,
        )

    async def _ingest(
        self,
        item: TrackSourceItem,
        seen: set[SourceKey],
        seen_tracks: set[str],
        sources: dict[str, TrackSource],
    ) -> None:
        track: Track = item.track
        source = item.source
        added_at = source.added_at or track.added_at
        if added_at is not None and track.added_at is None:
            track = replace(track, added_at=added_at)
        await self.db.upsert_track(track)
        await self.db.upsert_source(source)

        seen.add((source.spotify_id, source.collection_type, source.collection_id))
        seen_tracks.add(track.spotify_id)
        current = sources.get(track.spotify_id)
        if current is None or _source_rank(source) < _source_rank(current):
            sources[track.spotify_id] = source
