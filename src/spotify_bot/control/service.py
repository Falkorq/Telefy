"""Backend implementation of the owner control panel."""

from __future__ import annotations

from ..config import Settings
from ..coverage import compute_coverage
from ..db import Database
from ..models import Collection, utcnow_iso
from ..pause import PAUSED_STATE_KEY, PauseGate
from ..spotify.client import SpotifyClient, parse_playlist_id
from ..spotify.poll import PollResult, SpotifyPoller
from .contracts import (
    ControlError,
    CoverageSummary,
    DashboardData,
    PlaylistError,
    SyncSummary,
)


class CollectionService:
    """Collection management, polling and dashboard data for the panel."""

    def __init__(
        self,
        db: Database,
        settings: Settings,
        client: SpotifyClient,
        poller: SpotifyPoller | None = None,
        pause_gate: PauseGate | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.client = client
        self.poller = poller or SpotifyPoller(db, client, settings)
        self.pause_gate = pause_gate or PauseGate(db)

    async def bootstrap(self) -> None:
        """Seed liked and configured playlists once per database."""
        await self.db.bootstrap_collections(self.settings.playlist_id_list)

    async def dashboard(self, channel_id: int) -> DashboardData:
        await self.bootstrap()
        collections = tuple(await self.db.list_collections(enabled_only=False))
        paused = await self.db.get_state(PAUSED_STATE_KEY, "0") == "1"
        return DashboardData(
            collections=collections,
            active_channel_id=self.settings.active_channel_id,
            prod_enabled=self.settings.prod_enabled,
            paused=paused,
            posted=await self.db.count_posts(channel_id),
            total_tracks=await self.db.count_active_tracks(),
        )

    async def add_playlist(self, url: str, channel_id: int) -> Collection:
        """Validate and store a playlist, queuing its first backfill."""
        playlist_id = parse_playlist_id(url)
        if playlist_id is None:
            raise PlaylistError("Не удалось распознать ссылку на плейлист Spotify.")
        try:
            info = await self.client.get_playlist(playlist_id)
        except Exception as exc:  # every client failure is owner-facing
            raise PlaylistError("Плейлист недоступен или удалён в Spotify.") from exc
        if not info.contents_available:
            raise PlaylistError(
                "Spotify не отдаёт треки этого плейлиста. В Development Mode "
                "доступны только плейлисты, которыми владеет аккаунт, или "
                "плейлисты, где он collaborator."
            )

        collection = Collection(
            id=playlist_id,
            kind="playlist",
            name=info.name or "Плейлист",
            owner_name=info.owner_name,
            image_url=info.image_url,
            track_count=info.track_count,
            enabled=True,
            backfill_pending=True,
        )
        await self.db.upsert_collection(collection)
        stored = await self.db.get_collection(playlist_id)
        if stored is None:  # pragma: no cover - the upsert just wrote it
            raise ControlError("Не удалось сохранить плейлист.")
        return stored

    async def toggle_collection(
        self, collection_id: str, enabled: bool
    ) -> Collection:
        if collection_id == "liked":
            await self.bootstrap()
        current = await self.db.get_collection(collection_id)
        if current is None:
            raise ControlError("Коллекция не найдена.")

        async with self.db.transaction():
            updated = await self.db.set_collection_enabled(
                collection_id, enabled, backfill_pending=enabled
            )
            if updated is None:  # pragma: no cover - the row was just checked
                raise ControlError("Коллекция не найдена.")
            if not enabled:
                await self.db.deactivate_collection_sources(collection_id)
                await self.db.cancel_inactive_jobs(self.settings.active_channel_id)
        return updated

    async def remove_collection(self, collection_id: str) -> None:
        """Disable a playlist but keep its row for history."""
        if collection_id == "liked":
            raise ControlError("Избранное нельзя удалить, только отключить.")
        current = await self.db.get_collection(collection_id)
        if current is None:
            raise ControlError("Коллекция не найдена.")

        async with self.db.transaction():
            await self.db.set_collection_enabled(
                collection_id, False, backfill_pending=False
            )
            await self.db.deactivate_collection_sources(collection_id)
            await self.db.cancel_inactive_jobs(self.settings.active_channel_id)

    async def toggle_liked(self, enabled: bool) -> Collection:
        return await self.toggle_collection("liked", enabled)

    async def sync(self, channel_id: int) -> SyncSummary:
        result: PollResult = await self.poller.poll(channel_id)
        return SyncSummary(
            added=result.added,
            updated=result.updated,
            enqueued=result.enqueued,
            cancelled=result.cancelled,
            errors=tuple(
                f"{failure.name}: {failure.error}" for failure in result.failures
            ),
        )

    async def coverage(self, channel_id: int) -> CoverageSummary:
        report = await compute_coverage(
            self.db, channel_id, target=self.settings.coverage_target
        )
        missing = tuple(
            (f"{item.artist} — {item.title}", item.reason)
            for item in report.missing[:5]
        )
        return CoverageSummary(
            percent=report.percent,
            total=report.total,
            covered=report.covered,
            posted=report.posted,
            missing=missing,
        )

    async def approve_review(self, review_id: int) -> bool:
        review = await self.db.approve_match_review(review_id)
        if review is None:
            return False
        await self.db.execute(
            "UPDATE jobs SET status='pending', available_at=NULL, last_error=NULL, "
            "attempts=0, updated_at=? WHERE spotify_id=? "
            "AND status IN ('missing', 'failed')",
            (utcnow_iso(), review.spotify_id),
        )
        return True

    async def reject_review(self, review_id: int) -> bool:
        review = await self.db.reject_match_review(review_id)
        if review is None:
            return False
        await self.db.execute(
            "UPDATE jobs SET status='cancelled', last_error='owner rejected', "
            "updated_at=? WHERE spotify_id=? AND status IN ('missing', 'failed')",
            (utcnow_iso(), review.spotify_id),
        )
        return True

    async def set_paused(self, paused: bool) -> None:
        await self.pause_gate.set_paused(paused)
