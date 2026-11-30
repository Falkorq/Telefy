"""Contracts shared by the control backend and the Telegram panel."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..models import Collection


class ControlError(Exception):
    """Base error for owner-facing control actions."""


class PlaylistError(ControlError):
    """The supplied playlist link could not be resolved."""


@dataclass(frozen=True, kw_only=True)
class SyncSummary:
    added: int = 0
    updated: int = 0
    enqueued: int = 0
    cancelled: int = 0
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class DashboardData:
    collections: tuple[Collection, ...]
    active_channel_id: int
    prod_enabled: bool
    paused: bool
    posted: int
    total_tracks: int


@dataclass(frozen=True, kw_only=True)
class CoverageSummary:
    percent: float
    total: int
    covered: int
    posted: int
    missing: tuple[tuple[str, str], ...] = ()


class ControlService(Protocol):
    """Backend operations used by the owner panel."""

    async def dashboard(self, channel_id: int) -> DashboardData: ...

    async def add_playlist(self, url: str, channel_id: int) -> Collection: ...

    async def toggle_collection(self, collection_id: str, enabled: bool) -> Collection: ...

    async def remove_collection(self, collection_id: str) -> None: ...

    async def toggle_liked(self, enabled: bool) -> Collection: ...

    async def sync(self, channel_id: int) -> SyncSummary: ...

    async def coverage(self, channel_id: int) -> CoverageSummary: ...

    async def approve_review(self, review_id: int) -> bool: ...

    async def reject_review(self, review_id: int) -> bool: ...

    async def set_paused(self, paused: bool) -> None: ...
