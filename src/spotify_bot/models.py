"""Domain models mirroring the SQLite schema."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

CollectionType = Literal["liked", "playlist", "manual"]
CollectionKind = Literal["liked", "playlist"]
JobKind = Literal["backfill", "steady", "manual"]
JobStatus = Literal["pending", "processing", "missing", "failed", "cancelled", "done"]
ManualIngestStatus = Literal["queued", "posted", "duplicate", "failed"]
MatchStatus = Literal["matched", "missing"]
MatchReviewStatus = Literal["pending", "approved", "rejected", "used"]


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
    sample_rate: int | None = None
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


class MatchReason(StrEnum):
    """Stable reason codes written to ``match_reports`` and owner reports."""

    MATCHED = "matched"
    NO_CANDIDATES = "no_candidates"
    BELOW_THRESHOLD = "below_threshold"
    DURATION_MISMATCH = "duration_mismatch"
    DOWNLOAD_FAILED = "download_failed"
    BOT_CHECK = "bot_check"
    GEO_BLOCKED = "geo_blocked"
    AGE_RESTRICTED = "age_restricted"


NEGATIVE_MATCH_REASONS = frozenset(
    {
        MatchReason.NO_CANDIDATES,
        MatchReason.BELOW_THRESHOLD,
        MatchReason.DURATION_MISMATCH,
        MatchReason.DOWNLOAD_FAILED,
        MatchReason.BOT_CHECK,
        MatchReason.GEO_BLOCKED,
        MatchReason.AGE_RESTRICTED,
    }
)


@dataclass(frozen=True, kw_only=True)
class CandidateReport:
    """One YouTube search candidate as shown in a missing report."""

    video_id: str
    title: str
    channel: str | None = None
    duration_s: float | None = None
    score: float | None = None
    rejected: str | None = None
    url: str | None = None
    signals: tuple[str, ...] = ()
    penalties: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "title": self.title,
            "channel": self.channel,
            "duration_s": self.duration_s,
            "score": self.score,
            "rejected": self.rejected,
            "url": self.url,
            "signals": list(self.signals),
            "penalties": list(self.penalties),
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "CandidateReport":
        return cls(
            video_id=str(value.get("video_id") or ""),
            title=str(value.get("title") or ""),
            channel=_optional_str(value.get("channel")),
            duration_s=_optional_float(value.get("duration_s")),
            score=_optional_float(value.get("score")),
            rejected=_optional_str(value.get("rejected")),
            url=_optional_str(value.get("url")),
            signals=tuple(str(item) for item in value.get("signals") or ()),
            penalties=tuple(str(item) for item in value.get("penalties") or ()),
        )


@dataclass(frozen=True, kw_only=True)
class MatchReport:
    """Durable outcome of one acquisition attempt for a Spotify track."""

    spotify_id: str
    status: MatchStatus
    reason_code: MatchReason
    query: str | None = None
    attempted_sources: tuple[str, ...] = ()
    candidates: tuple[CandidateReport, ...] = ()
    source: str | None = None
    duration_diff_s: float | None = None
    actual_codec: str | None = None
    actual_bitrate: int | None = None
    actual_duration_s: float | None = None
    actual_sample_rate: int | None = None
    search_ms: int | None = None
    download_ms: int | None = None
    probe_ms: int | None = None
    http_status: int | None = None
    fingerprint: str | None = None
    created_at: str = field(default_factory=utcnow_iso)
    updated_at: str = field(default_factory=utcnow_iso)

    def to_dict(self, *, include_timestamps: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "spotify_id": self.spotify_id,
            "status": self.status,
            "reason_code": self.reason_code.value,
            "query": self.query,
            "attempted_sources": list(self.attempted_sources),
            "candidates": [item.to_dict() for item in self.candidates[:3]],
            "source": self.source,
            "duration_diff_s": self.duration_diff_s,
            "actual": {
                "codec": self.actual_codec,
                "bitrate": self.actual_bitrate,
                "duration_s": self.actual_duration_s,
                "sample_rate": self.actual_sample_rate,
            },
            "timings": {
                "search_ms": self.search_ms,
                "download_ms": self.download_ms,
                "probe_ms": self.probe_ms,
            },
            "http_status": self.http_status,
        }
        if include_timestamps:
            payload["created_at"] = self.created_at
            payload["updated_at"] = self.updated_at
        return payload


@dataclass(frozen=True, kw_only=True)
class MatchReview:
    """A borderline YouTube candidate awaiting an owner decision."""

    spotify_id: str
    video_id: str
    url: str
    title: str
    channel: str | None = None
    duration_s: float | None = None
    score: float | None = None
    reason_code: str | None = None
    status: MatchReviewStatus = "pending"
    id: int | None = None
    created_at: str = field(default_factory=utcnow_iso)
    updated_at: str = field(default_factory=utcnow_iso)
    notified_at: str | None = None


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None
