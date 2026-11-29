"""Domain models mirroring the SQLite schema."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

CollectionType = Literal["liked", "playlist", "manual"]
CollectionKind = Literal["liked", "playlist"]
JobKind = Literal["backfill", "steady", "manual"]
JobStatus = Literal["pending", "processing", "missing", "failed", "cancelled", "done"]
ManualIngestStatus = Literal["queued", "posted", "duplicate", "failed"]


def utcnow_iso() -> str:
    """Current UTC time as an ISO-8601 string with second precision."""
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True, kw_only=True)
class Track:
    spotify_id: str
    isrc: str | None = None
    title: str = ""
    artist: str = ""
    album: str | None = None
    year: int | None = None
    duration_ms: int | None = None
    explicit: bool = False
    cover_url: str | None = None
    spotify_url: str | None = None
    track_number: int | None = None
    disc_number: int | None = None
    album_type: str | None = None
    total_tracks: int | None = None
    added_at: str | None = None
    primary_source_id: int | None = None


@dataclass(frozen=True, kw_only=True)
class TrackSource:
    spotify_id: str
    collection_type: CollectionType
    collection_name: str
    collection_id: str | None = None
    position: int | None = None
    added_at: str | None = None
    active: bool = True
    id: int | None = None


@dataclass(frozen=True, kw_only=True)
class Collection:
    """A Spotify source shown in the owner panel."""

    id: str
    kind: CollectionKind
    name: str
    owner_name: str | None = None
    image_url: str | None = None
    track_count: int | None = None
    enabled: bool = True
    backfill_pending: bool = False
    added_at: str = field(default_factory=utcnow_iso)
    last_polled_at: str | None = None
    last_error: str | None = None
    revision: int = 0


@dataclass(frozen=True, kw_only=True)
class AudioFile:
    path: Path
    matched_spotify_id: str | None = None
    isrc: str | None = None
    title: str | None = None
    artist: str | None = None
    duration_s: float | None = None
    codec: str | None = None
    bitrate: int | None = None
    size: int | None = None
    source: str | None = None
    created_at: str = field(default_factory=utcnow_iso)
    deleted_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class Job:
    channel_id: int
    kind: JobKind
    status: JobStatus = "pending"
    spotify_id: str | None = None
    file_path: Path | None = None
    file_unique_id: str | None = None
    priority: int = 0
    attempts: int = 0
    last_error: str | None = None
    order_key: int = 0
    raw_chat_id: int | None = None
    raw_message_id: int | None = None
    available_at: str | None = None
    created_at: str = field(default_factory=utcnow_iso)
    updated_at: str = field(default_factory=utcnow_iso)
    id: int | None = None


@dataclass(frozen=True, kw_only=True)
class Post:
    channel_id: int
    post_key: str
    spotify_id: str | None = None
    file_unique_id: str | None = None
    card_path: Path | None = None
    photo_message_id: int | None = None
    audio_message_id: int | None = None
    posted_at: str = field(default_factory=utcnow_iso)


@dataclass(frozen=True, kw_only=True)
class ManualIngest:
    ingest_key: str
    channel_id: int
    message_id: int
    status: ManualIngestStatus = "queued"
    update_id: int | None = None
    file_unique_id: str | None = None
    spotify_id: str | None = None
    raw_chat_id: int | None = None
    raw_message_id: int | None = None
    created_at: str = field(default_factory=utcnow_iso)
