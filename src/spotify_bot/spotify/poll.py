"""Spotify polling: upsert the library and enqueue backfill/steady jobs."""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..config import Settings
from ..db import Database, SourceKey
from ..models import Collection as CollectionModel
from ..models import JobKind, Track, TrackSource
from ..queue import order_key_for
from .client import PlaylistInfo, SpotifyClient, TrackSourceItem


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


def _error_text(exc: Exception) -> str:
    message = str(exc).strip()
    return message or type(exc).__name__


class SpotifyPoller:
    """Fetch enabled collections, then enqueue unpublished tracks."""

    def __init__(self, db: Database, client: SpotifyClient, settings: Settings) -> None:
        self.db = db
        self.client = client
        self.settings = settings

    async def poll(self, channel_id: int) -> PollResult:
        # A manual sync and the scheduler tick may use different poller
        # instances; the lock on the shared Database keeps them apart.
        async with self.db.poll_lock:
            return await self._poll_locked(channel_id)

    async def _poll_locked(self, channel_id: int) -> PollResult:
        await self.db.bootstrap_collections(self.settings.playlist_id_list)
        collections = await self.db.list_collections()
        enabled = [collection for collection in collections if collection.enabled]

        # A disabled source is not fetched, so none of its old sources may
        # stay active while its jobs keep waiting.
        for collection in collections:
            if not collection.enabled:
                await self.db.deactivate_collection_sources(collection.id)

        existing = {
            row["spotify_id"]
            for row in await self.db.fetch_all("SELECT spotify_id FROM tracks")
        }
        seen: set[SourceKey] = set()
        seen_tracks: set[str] = set()
        sources: dict[str, TrackSource] = {}
        pending_tracks: set[str] = set()
        fetched: set[str] = set()
        metadata: dict[str, PlaylistInfo] = {}
        counts: dict[str, int] = {}
        failures: dict[str, Exception] = {}

        for collection in enabled:
            try:
                info, count = await self._fetch_collection(
                    collection, seen, seen_tracks, sources, pending_tracks
                )
            except Exception as exc:  # noqa: BLE001 - one bad source must not hide the rest
                failures[collection.id] = exc
                continue
            fetched.add(collection.id)
            counts[collection.id] = count
            if info is not None:
                metadata[collection.id] = info

        for collection_id, failure in failures.items():
            await self.db.set_collection_error(
                collection_id, _error_text(failure)
            )
        if enabled and not fetched:
            # A total Spotify outage stays visible to the scheduler and the
            # owner; a single broken playlist does not abort the whole poll.
            first_failure = next(iter(failures.values()), None)
            if first_failure is not None:
                raise first_failure

        added = len(seen_tracks - existing)
        updated = len(seen_tracks & existing)

        await self.db.deactivate_missing_sources(
            channel_id, seen, collection_ids=fetched
        )
        cancelled = await self.db.cancel_inactive_jobs(channel_id)

        state_key = f"initial_sync_completed:{channel_id}"
        completed = await self.db.get_state(state_key) == "1"

        enqueued = 0
        tracks = await self.db.active_tracks_without_post(channel_id)
        async with self.db.transaction():
            for track in tracks:
                # Manual-only tracks are driven by their manual job, not by
                # backfill/steady scheduling.
                source = sources.get(track.spotify_id)
                if source is None:
                    continue
                kind = self._job_kind(completed, track, pending_tracks)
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

            # Only after the jobs are safely queued may a collection drop its
            # backfill flag, so a failed enqueue is retried on the next poll.
            for collection in enabled:
                if collection.id not in fetched:
                    continue
                info = metadata.get(collection.id)
                await self.db.mark_collection_polled(
                    collection.id,
                    name=info.name if info is not None else None,
                    owner_name=info.owner_name if info is not None else None,
                    image_url=info.image_url if info is not None else None,
                    track_count=(
                        info.track_count
                        if info is not None and info.track_count is not None
                        else counts.get(collection.id)
                    ),
                )

        return PollResult(
            added=added,
            updated=updated,
            enqueued=enqueued,
            cancelled=cancelled,
        )

    async def _fetch_collection(
        self,
        collection: CollectionModel,
        seen: set[SourceKey],
        seen_tracks: set[str],
        sources: dict[str, TrackSource],
        pending_tracks: set[str],
    ) -> tuple[PlaylistInfo | None, int]:
        if collection.kind == "liked":
            count = 0
            async for item in self.client.iter_liked():
                await self._ingest(
                    item,
                    seen,
                    seen_tracks,
                    sources,
                    pending_tracks,
                    pending=collection.backfill_pending,
                )
                count += 1
            return None, count

        info = await self.client.get_playlist(collection.id)
        count = 0
        async for item in self.client.iter_playlist_tracks(collection.id):
            await self._ingest(
                item,
                seen,
                seen_tracks,
                sources,
                pending_tracks,
                pending=collection.backfill_pending,
            )
            count += 1
        return info, count

    @staticmethod
    def _job_kind(
        completed: bool, track: Track, pending_tracks: set[str]
    ) -> JobKind:
        if not completed or track.spotify_id in pending_tracks:
            return "backfill"
        return "steady"

    async def _ingest(
        self,
        item: TrackSourceItem,
        seen: set[SourceKey],
        seen_tracks: set[str],
        sources: dict[str, TrackSource],
        pending_tracks: set[str],
        *,
        pending: bool,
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
        if pending:
            pending_tracks.add(track.spotify_id)
        current = sources.get(track.spotify_id)
        if current is None or _source_rank(source) < _source_rank(current):
            sources[track.spotify_id] = source
