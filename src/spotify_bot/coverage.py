"""Library coverage: how many active Spotify tracks have a matching file."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path

from .db import Database
from .models import (
    AudioFile,
    CandidateReport,
    MatchReason,
    MatchReport,
    Track,
    utcnow_iso,
)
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
    "reason_code",
    "query",
    "attempted_sources",
    "top_candidates",
    "source",
    "actual_codec",
    "actual_bitrate",
    "actual_duration_s",
    "actual_sample_rate",
)


@dataclass(frozen=True)
class MatchMetrics:
    """Aggregates over persisted acquisition reports."""

    attempted: int = 0
    matched: int = 0
    missing: int = 0
    reason_counts: dict[str, int] = field(default_factory=dict)
    http_403: int = 0
    http_429: int = 0
    p50_search_ms: float | None = None
    p95_search_ms: float | None = None
    p50_download_ms: float | None = None
    p95_download_ms: float | None = None
    wrong_match_rate: float | None = None

    @property
    def match_rate(self) -> float:
        if self.attempted <= 0:
            return 0.0
        return self.matched / self.attempted * 100.0

    @property
    def missing_rate(self) -> float:
        if self.attempted <= 0:
            return 0.0
        return self.missing / self.attempted * 100.0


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
    reason_code: str = "no_candidates"
    query: str | None = None
    attempted_sources: tuple[str, ...] = ()
    candidates: tuple[CandidateReport, ...] = ()
    source: str | None = None
    actual_codec: str | None = None
    actual_bitrate: int | None = None
    actual_duration_s: float | None = None
    actual_sample_rate: int | None = None


@dataclass(frozen=True)
class CoverageReport:
    """Coverage summary for one channel's active track set."""

    total: int
    covered: int
    by_step: dict[MatchStep, int] = field(default_factory=dict)
    posted: int = 0
    missing: list[MissingTrack] = field(default_factory=list)
    target: int = 85
    metrics: MatchMetrics | None = None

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
    reports = {report.spotify_id: report for report in await db.list_match_reports()}

    by_step: dict[MatchStep, int] = {step: 0 for step in MatchStep}
    missing: list[MissingTrack] = []
    covered = 0
    for track in tracks:
        result = best_match(track, files)
        if result is not None:
            covered += 1
            by_step[result.step] += 1
            continue
        missing.append(_missing_track(track, files, reports.get(track.spotify_id)))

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
        metrics=_build_metrics(list(reports.values())),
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
    if report.metrics is not None and report.metrics.attempted:
        reasons = ", ".join(
            f"{name}: {count}"
            for name, count in sorted(report.metrics.reason_counts.items())
        )
        lines.append(
            "Match attempts: "
            f"{report.metrics.attempted} (matched {report.metrics.matched}, "
            f"missing {report.metrics.missing})"
        )
        if reasons:
            lines.append(f"Reasons: {reasons}")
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
                    "reason_code": item.reason_code,
                    "query": item.query or "",
                    "attempted_sources": ",".join(item.attempted_sources),
                    "top_candidates": json.dumps(
                        [candidate.to_dict() for candidate in item.candidates[:3]],
                        ensure_ascii=False,
                    ),
                    "source": item.source or "",
                    "actual_codec": item.actual_codec or "",
                    "actual_bitrate": (
                        item.actual_bitrate if item.actual_bitrate is not None else ""
                    ),
                    "actual_duration_s": _format_diff(item.actual_duration_s),
                    "actual_sample_rate": (
                        item.actual_sample_rate
                        if item.actual_sample_rate is not None
                        else ""
                    ),
                }
            )
    return path


def _missing_track(
    track: Track,
    files: list[AudioFile],
    report: MatchReport | None = None,
) -> MissingTrack:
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

    reason_code = _legacy_reason_code(reason)
    if report is not None and report.status == "missing":
        reason_code = report.reason_code.value
        return MissingTrack(
            spotify_id=track.spotify_id,
            title=track.title,
            artist=track.artist,
            album=track.album,
            reason=report.reason_code.value,
            isrc=track.isrc,
            year=track.year,
            duration_ms=track.duration_ms,
            spotify_url=track.spotify_url,
            top_candidate_path=None,
            top_candidate_score=None,
            duration_diff_s=report.duration_diff_s,
            reason_code=reason_code,
            query=report.query,
            attempted_sources=report.attempted_sources,
            candidates=report.candidates[:3],
            source=report.source,
            actual_codec=report.actual_codec,
            actual_bitrate=report.actual_bitrate,
            actual_duration_s=report.actual_duration_s,
            actual_sample_rate=report.actual_sample_rate,
        )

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
        reason_code=reason_code,
    )


def _legacy_reason_code(reason: str) -> str:
    if reason == "duration mismatch":
        return MatchReason.DURATION_MISMATCH.value
    if reason in {"no files", "missing tags"}:
        return MatchReason.NO_CANDIDATES.value
    return MatchReason.BELOW_THRESHOLD.value


def _build_metrics(reports: list[MatchReport]) -> MatchMetrics:
    counts: dict[str, int] = {}
    for report in reports:
        if report.status != "missing":
            continue
        counts[report.reason_code.value] = counts.get(report.reason_code.value, 0) + 1
    search_values = [
        float(report.search_ms) for report in reports if report.search_ms is not None
    ]
    download_values = [
        float(report.download_ms) for report in reports if report.download_ms is not None
    ]
    matched = sum(1 for report in reports if report.status == "matched")
    return MatchMetrics(
        attempted=len(reports),
        matched=matched,
        missing=len(reports) - matched,
        reason_counts=dict(sorted(counts.items())),
        http_403=sum(1 for report in reports if report.http_status == 403),
        http_429=sum(1 for report in reports if report.http_status == 429),
        p50_search_ms=_percentile(search_values, 50),
        p95_search_ms=_percentile(search_values, 95),
        p50_download_ms=_percentile(download_values, 50),
        p95_download_ms=_percentile(download_values, 95),
    )


def _percentile(values: list[float], percentile: int) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (percentile / 100.0) * (len(ordered) - 1)
    lower = int(rank)
    upper = min(len(ordered) - 1, lower + 1)
    fraction = rank - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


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
