"""Spotify polling: snapshot collections, then enqueue backfill/steady jobs."""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..config import Settings
from ..db import Database, SourceKey
from ..models import Collection as CollectionModel
from ..models import JobKind, Track, TrackSource
from ..queue import order_key_for
from .client import PlaylistInfo, SpotifyClient, TrackSourceItem


@dataclass(frozen=True)
class PollFailure:
    """One collection that could not be fetched in this poll."""

    collection_id: str
    name: str
    error: str


@dataclass(frozen=True)
class PollResult:
    """Summary of one poll cycle."""

    added: int
    updated: int
    enqueued: int
    cancelled: int
    failures: tuple[PollFailure, ...] = ()


@dataclass(frozen=True)
class _Snapshot:
    """A complete fetch that has not touched SQLite yet."""

    collection: CollectionModel
    info: PlaylistInfo | None
    items: tuple[TrackSourceItem, ...]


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

        snapshots: list[_Snapshot] = []
        failures: list[tuple[CollectionModel, Exception]] = []
        for collection in enabled:
            try:
                info, items = await self._fetch_collection(collection)
            except Exception as exc:  # noqa: BLE001 - one bad source must not hide the rest
                failures.append((collection, exc))
                continue
            snapshots.append(_Snapshot(collection, info, items))

        applicable: list[_Snapshot] = []
        active_failures: list[PollFailure] = []
        added = updated = enqueued = cancelled = 0

        async with self.db.transaction():
            current = {
                item.id: item for item in await self.db.list_collections()
            }
            for failed, failure in failures:
                current_failed = current.get(failed.id)
                if current_failed is not None and current_failed.enabled:
                    active_failures.append(
                        PollFailure(
                            collection_id=failed.id,
                            name=current_failed.name,
                            error=_error_text(failure),
                        )
                    )
                    await self.db.set_collection_error(
                        failed.id, _error_text(failure)
                    )

            # A control action may have changed or disabled a collection while
            # Spotify was being read. Applying a stale snapshot would undo it.
            for snapshot in snapshots:
                current_collection = current.get(snapshot.collection.id)
                if (
                    current_collection is None
                    or not current_collection.enabled
                    or current_collection.revision != snapshot.collection.revision
                ):
                    continue
                applicable.append(snapshot)

            existing = {
                row["spotify_id"]
                for row in await self.db.fetch_all("SELECT spotify_id FROM tracks")
            }
            seen: set[SourceKey] = set()
            seen_tracks: set[str] = set()
            sources: dict[str, TrackSource] = {}
            pending_tracks: set[str] = set()
            for snapshot in applicable:
                for item in snapshot.items:
                    await self._ingest(
                        item,
                        seen,
                        seen_tracks,
                        sources,
                        pending_tracks,
                        pending=snapshot.collection.backfill_pending,
                    )

            applied_ids = {snapshot.collection.id for snapshot in applicable}
            for collection in current.values():
                if not collection.enabled:
                    await self.db.deactivate_collection_sources(collection.id)
            await self.db.deactivate_missing_sources(
                channel_id, seen, collection_ids=applied_ids
            )
            cancelled = await self.db.cancel_inactive_jobs(channel_id)

            added = len(seen_tracks - existing)
            updated = len(seen_tracks & existing)

            state_key = f"initial_sync_completed:{channel_id}"
            completed = await self.db.get_state(state_key) == "1"

            enqueued = 0
            tracks = await self.db.active_tracks_without_post(channel_id)
            for track in tracks:
                # Manual-only tracks are driven by their manual job, not by
                # backfill/steady scheduling. A track from a failed or stale
                # collection has no source in this snapshot and is skipped.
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
            for snapshot in applicable:
                info = snapshot.info
                await self.db.mark_collection_polled(
                    snapshot.collection.id,
                    name=info.name if info is not None else None,
                    owner_name=info.owner_name if info is not None else None,
                    image_url=info.image_url if info is not None else None,
                    track_count=(
                        info.track_count
                        if info is not None and info.track_count is not None
                        else len(snapshot.items)
                    ),
                )

        if not snapshots and active_failures:
            # A total Spotify outage stays visible to the scheduler and the
            # owner. Partial failures are returned in ``failures`` instead.
            matching = next(
                failure
                for failed, failure in failures
                if current.get(failed.id) is not None
                and current[failed.id].enabled
            )
            raise matching

        return PollResult(
            added=added,
            updated=updated,
            enqueued=enqueued,
            cancelled=cancelled,
            failures=tuple(active_failures),
        )

    async def _fetch_collection(
        self, collection: CollectionModel
    ) -> tuple[PlaylistInfo | None, tuple[TrackSourceItem, ...]]:
        items: list[TrackSourceItem] = []
        if collection.kind == "liked":
            async for item in self.client.iter_liked():
                items.append(item)
            return None, tuple(items)

        info = await self.client.get_playlist(collection.id)
        if not info.contents_available:
            raise RuntimeError(
                "Spotify не отдаёт содержимое плейлиста: Development Mode "
                "разрешает только плейлисты владельца или collaborator"
            )
        async for item in self.client.iter_playlist_tracks(collection.id):
            items.append(item)
        return info, tuple(items)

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
