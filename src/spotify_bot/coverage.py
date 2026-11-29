"""Library coverage: how many active Spotify tracks have a matching file."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

from .db import Database
from .models import AudioFile, Track, utcnow_iso
from .spotify.matcher import (
    FUZZY_THRESHOLD,
    MAX_DURATION_DIFF_S,
    MatchStep,
    best_match,
    candidate_score,
    duration_diff_s,
)

MISSING_CSV_FIELDS: tuple[str, ...] = (
    "spotify_id",
    "isrc",
    "title",
    "artist",
    "album",
    "year",
    "duration_ms",
    "spotify_url",
    "reason",
    "top_candidate_path",
    "top_candidate_score",
    "duration_diff_s",
    "updated_at",
)


@dataclass(frozen=True)
class MissingTrack:
    """One active Spotify track that has no matching file."""

    spotify_id: str
    title: str
    artist: str
    album: str | None
    reason: str
    isrc: str | None = None
    year: int | None = None
    duration_ms: int | None = None
    spotify_url: str | None = None
    top_candidate_path: str | None = None
    top_candidate_score: float | None = None
    duration_diff_s: float | None = None


@dataclass(frozen=True)
class CoverageReport:
    """Coverage summary for one channel's active track set."""

    total: int
    covered: int
    by_step: dict[MatchStep, int] = field(default_factory=dict)
    posted: int = 0
    missing: list[MissingTrack] = field(default_factory=list)
    target: int = 85

    @property
    def percent(self) -> float:
        if self.total <= 0:
            return 0.0
        return self.covered / self.total * 100

    @property
    def target_met(self) -> bool:
        return self.percent >= self.target


async def compute_coverage(
    db: Database,
    channel_id: int,
    target: int = 85,
    on_disk: bool = False,
) -> CoverageReport:
    """Measure coverage of active tracks against indexed files.

    By default coverage is historical: a ``files`` row counts even when
    ``deleted_at`` is set. With ``on_disk=True`` soft-deleted rows are ignored.
    """
    tracks = await db.get_active_tracks(channel_id)
    files = await db.get_files()
    if on_disk:
        files = [file for file in files if file.deleted_at is None]

    by_step: dict[MatchStep, int] = {step: 0 for step in MatchStep}
    missing: list[MissingTrack] = []
    covered = 0
    for track in tracks:
        result = best_match(track, files)
        if result is not None:
            covered += 1
            by_step[result.step] += 1
            continue
        missing.append(_missing_track(track, files))

    posted = int(
        await db.scalar(
            """
            SELECT COUNT(DISTINCT p.spotify_id)
            FROM posts AS p
            JOIN track_sources AS s ON s.spotify_id = p.spotify_id
            WHERE p.channel_id = ? AND s.active = 1 AND p.spotify_id IS NOT NULL
            """,
            (channel_id,),
        )
        or 0
    )

    return CoverageReport(
        total=len(tracks),
        covered=covered,
        by_step=by_step,
        posted=posted,
        missing=missing,
        target=target,
    )


def format_coverage(report: CoverageReport) -> str:
    """Render a human-readable coverage summary."""
    status = "OK" if report.target_met else "NOT MET"
    lines = [
        f"Spotify tracks: {report.total}",
        (
            f"Covered: {report.covered} ({_display_percent(report)}%)  "
            f"target: {report.target}% \u2014 {status}"
        ),
        f"  ISRC: {report.by_step.get(MatchStep.ISRC, 0)}",
        f"  normalized: {report.by_step.get(MatchStep.NORMALIZED, 0)}",
        f"  fuzzy: {report.by_step.get(MatchStep.FUZZY, 0)}",
        f"Posted: {report.posted}",
        f"Missing: {len(report.missing)}",
    ]
    if report.missing:
        lines.append("Top missing:")
        for index, item in enumerate(report.missing[:20], start=1):
            lines.append(f"  {index}. {item.artist} \u2014 {item.title} ({item.reason})")
        hidden = len(report.missing) - 20
        if hidden > 0:
            lines.append(f"  ... and {hidden} more")
    return "\n".join(lines)


def write_missing_csv(report: CoverageReport, path: Path) -> Path:
    """Write the missing-track report used by ``bot coverage --csv``."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    updated_at = utcnow_iso()
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=MISSING_CSV_FIELDS)
        writer.writeheader()
        for item in report.missing:
            writer.writerow(
                {
                    "spotify_id": item.spotify_id,
                    "isrc": item.isrc or "",
                    "title": item.title,
                    "artist": item.artist,
                    "album": item.album or "",
                    "year": item.year if item.year is not None else "",
                    "duration_ms": item.duration_ms if item.duration_ms is not None else "",
                    "spotify_url": item.spotify_url or "",
                    "reason": item.reason,
                    "top_candidate_path": item.top_candidate_path or "",
                    "top_candidate_score": _format_score(item.top_candidate_score),
                    "duration_diff_s": _format_diff(item.duration_diff_s),
                    "updated_at": updated_at,
                }
            )
    return path


def _missing_track(track: Track, files: list[AudioFile]) -> MissingTrack:
    reason = "no files"
    top_path: str | None = None
    top_score: float | None = None
    top_diff: float | None = None

    if files:
        candidate = files[0]
        top_score = candidate_score(track, candidate)
        for file in files[1:]:
            score = candidate_score(track, file)
            if score > top_score:
                candidate = file
                top_score = score
        top_path = str(candidate.path)
        top_diff = duration_diff_s(track, candidate)
        has_metadata = any(file.title or file.artist for file in files)
        if not has_metadata:
            reason = "missing tags"
        elif top_score >= FUZZY_THRESHOLD and (
            top_diff is None or top_diff > MAX_DURATION_DIFF_S
        ):
            reason = "duration mismatch"
        else:
            reason = "no match"

    return MissingTrack(
        spotify_id=track.spotify_id,
        title=track.title,
        artist=track.artist,
        album=track.album,
        reason=reason,
        isrc=track.isrc,
        year=track.year,
        duration_ms=track.duration_ms,
        spotify_url=track.spotify_url,
        top_candidate_path=top_path,
        top_candidate_score=top_score,
        duration_diff_s=top_diff,
    )


def _format_score(value: float | None) -> str:
    return "" if value is None else f"{value:.1f}"


def _format_diff(value: float | None) -> str:
    return "" if value is None else f"{value:.3f}"


def _display_percent(report: CoverageReport) -> str:
    """Truncate (never round up) the displayed percentage to one decimal."""
    if report.total <= 0:
        return "0.0"
    tenths = report.covered * 1000 // report.total
    return f"{tenths // 10}.{tenths % 10}"
