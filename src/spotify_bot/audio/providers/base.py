"""Provider protocol and shared helpers for audio acquisition."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol, runtime_checkable

from ...models import CandidateReport, MatchReason, Track

AUDIO_EXTENSIONS: Final = frozenset(
    {".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aiff", ".aif", ".webm"}
)


@dataclass(frozen=True, kw_only=True)
class ProviderResult:
    """A provider candidate plus the evidence needed for a match report."""

    source: str
    path: Path | None = None
    reason: MatchReason = MatchReason.MATCHED
    query: str | None = None
    candidates: tuple[CandidateReport, ...] = ()
    selected: CandidateReport | None = None
    review: CandidateReport | None = None
    review_id: int | None = None
    skip_duration_check: bool = False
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
    cache_hit: bool = False

    @property
    def matched(self) -> bool:
        return self.path is not None


@runtime_checkable
class AudioProvider(Protocol):
    """A best-effort source of a candidate audio file for one track."""

    name: str

    async def acquire(self, track: Track) -> Path | None:
        """Return a downloaded candidate path, or ``None`` when unavailable."""
        ...


@runtime_checkable
class ReportingAudioProvider(Protocol):
    """Optional provider extension carrying candidate search evidence."""

    name: str

    async def acquire_result(self, track: Track) -> ProviderResult: ...


def newest_audio_file(directory: Path) -> Path | None:
    """Newest audio file below ``directory``, including nested folders."""
    candidates = [
        path
        for path in Path(directory).rglob("*")
        if path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path.stat().st_mtime_ns, str(path)))
