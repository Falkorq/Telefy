"""Unit tests for library coverage and missing-track reporting."""

import csv
import re
from dataclasses import replace

import pytest

from spotify_bot.coverage import (
    MISSING_CSV_FIELDS,
    CoverageReport,
    MissingTrack,
    compute_coverage,
    format_coverage,
    write_missing_csv,
)
from spotify_bot.models import (
    AudioFile,
    CandidateReport,
    MatchReason,
    MatchReport,
    Post,
    Track,
    TrackSource,
    utcnow_iso,
)
from spotify_bot.spotify.matcher import MatchStep

CHANNEL = 200


async def _add_track(db, track: Track) -> None:
    await db.upsert_track(track)
    await db.upsert_source(
        TrackSource(
            spotify_id=track.spotify_id,
            collection_type="liked",
            collection_id="liked",
            collection_name="Избранное",
            active=True,
        )
    )


@pytest.mark.asyncio
async def test_coverage_breakdown(db, track, audio_file, tmp_path):
    isrc_track = track
    fuzzy_track = replace(
        track,
        spotify_id="sp-track-2",
        isrc=None,
        title="Another Song",
        artist="Another Artist",
        duration_ms=180_000,
    )
    missing_track = replace(
        track,
        spotify_id="sp-track-3",
        isrc=None,
        title="Third Song",
        artist="Third Artist",
        duration_ms=200_000,
    )
    for item in (isrc_track, fuzzy_track, missing_track):
        await _add_track(db, item)

    await db.upsert_file(replace(audio_file, path=tmp_path / "one.mp3"))
    await db.upsert_file(
        AudioFile(
            path=tmp_path / "two.mp3",
            isrc=None,
            title=f"{fuzzy_track.title} (Official Audio)",
            artist=fuzzy_track.artist,
            duration_s=180.0,
            codec="mp3",
            bitrate=320_000,
            size=1,
            source="local",
        )
    )
    await db.insert_post(
        Post(
            channel_id=CHANNEL,
            post_key=f"spotify:{isrc_track.spotify_id}",
            spotify_id=isrc_track.spotify_id,
        )
    )

    report = await compute_coverage(db, CHANNEL)

    assert report.total == 3
    assert report.covered == 2
    assert report.percent == pytest.approx(66.7, abs=0.1)
    assert report.target == 85
    assert report.target_met is False
    assert report.by_step[MatchStep.ISRC] == 1
    assert report.by_step[MatchStep.NORMALIZED] == 0
    assert report.by_step[MatchStep.FUZZY] == 1
    assert report.posted == 1
    assert len(report.missing) == 1

    missing = report.missing[0]
    assert missing.spotify_id == missing_track.spotify_id
    assert missing.title == missing_track.title
    assert missing.artist == missing_track.artist
    assert missing.album == missing_track.album
    assert missing.reason == "no match"
    assert missing.top_candidate_path is not None
    assert missing.top_candidate_score is not None
    assert missing.top_candidate_score < 90


@pytest.mark.asyncio
async def test_coverage_on_disk_excludes_deleted_rows(db, track, tmp_path):
    live_track = replace(track, spotify_id="sp-live", isrc="AAAA00000001")
    deleted_track = replace(
        track,
        spotify_id="sp-deleted",
        isrc="AAAA00000002",
        title="Deleted Song",
        artist="Deleted Artist",
    )
    for item in (live_track, deleted_track):
        await _add_track(db, item)

    await db.upsert_file(
        AudioFile(
            path=tmp_path / "live.mp3",
            isrc=live_track.isrc,
            title=live_track.title,
            artist=live_track.artist,
            duration_s=216.0,
        )
    )
    await db.upsert_file(
        AudioFile(
            path=tmp_path / "gone.mp3",
            isrc=deleted_track.isrc,
            title=deleted_track.title,
            artist=deleted_track.artist,
            duration_s=216.0,
            deleted_at="2026-01-01T00:00:00+00:00",
        )
    )

    historical = await compute_coverage(db, CHANNEL)
    on_disk = await compute_coverage(db, CHANNEL, on_disk=True)

    assert historical.total == 2
    assert historical.covered == 2
    assert on_disk.total == 2
    assert on_disk.covered == 1
    assert [item.spotify_id for item in on_disk.missing] == [deleted_track.spotify_id]
    assert on_disk.missing[0].reason == "no match"


@pytest.mark.asyncio
async def test_coverage_empty_library(db):
    report = await compute_coverage(db, CHANNEL)

    assert report.total == 0
    assert report.covered == 0
    assert report.percent == 0.0
    assert report.posted == 0
    assert report.missing == []
    assert report.target_met is False
    assert "Spotify tracks: 0" in format_coverage(report)


@pytest.mark.asyncio
async def test_format_coverage_reports_target_and_missing(db, track):
    await _add_track(db, track)

    report = await compute_coverage(db, CHANNEL)
    text = format_coverage(report)

    assert "Spotify tracks: 1" in text
    assert "Covered: 0 (0.0%)" in text
    assert "target: 85%" in text
    assert "NOT MET" in text
    assert "  ISRC: 0" in text
    assert "  normalized: 0" in text
    assert "  fuzzy: 0" in text
    assert "Posted: 0" in text
    assert "Missing: 1" in text
    assert "Top missing:" in text
    assert "1. Tame Impala — The Less I Know the Better (no files)" in text


def test_format_coverage_marks_met_target():
    report = CoverageReport(
        total=10,
        covered=9,
        by_step={step: 0 for step in MatchStep},
        posted=4,
        missing=[],
        target=85,
    )

    text = format_coverage(report)

    assert "Covered: 9 (90.0%)" in text
    assert "OK" in text
    assert "Top missing:" not in text


def test_format_coverage_truncates_near_target_percentage():
    report = CoverageReport(
        total=133,
        covered=113,
        by_step={step: 0 for step in MatchStep},
        posted=0,
        missing=[],
        target=85,
    )

    text = format_coverage(report)
    match = re.search(r"Covered: 113 \(([\d.]+)%\)", text)

    assert match is not None
    assert float(match.group(1)) < 85.0
    assert "Covered: 113 (84.9%)" in text
    assert "NOT MET" in text


def test_write_missing_csv(tmp_path):
    report = CoverageReport(
        total=1,
        covered=0,
        by_step={step: 0 for step in MatchStep},
        posted=0,
        missing=[
            MissingTrack(
                spotify_id="sp-1",
                title="Song",
                artist="Artist",
                album="Album",
                reason="no match",
                isrc="USQE91500001",
                year=2015,
                duration_ms=216_000,
                spotify_url="https://open.spotify.com/track/sp-1",
                top_candidate_path="/inbox/candidate.mp3",
                top_candidate_score=88.5,
                duration_diff_s=2.5,
            )
        ],
        target=85,
    )
    path = tmp_path / "reports" / "missing.csv"

    result = write_missing_csv(report, path)

    assert result == path
    assert path.exists()
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert list(rows[0]) == list(MISSING_CSV_FIELDS)
    assert rows[0]["spotify_id"] == "sp-1"
    assert rows[0]["top_candidate_path"] == "/inbox/candidate.mp3"
    assert rows[0]["top_candidate_score"] == "88.5"
    assert rows[0]["reason_code"] == "no_candidates"
    assert rows[0]["updated_at"]


def test_write_missing_csv_empty_report_writes_header_only(tmp_path):
    report = CoverageReport(
        total=0,
        covered=0,
        by_step={step: 0 for step in MatchStep},
        posted=0,
        missing=[],
        target=85,
    )
    path = write_missing_csv(report, tmp_path / "missing.csv")

    lines = path.read_text(encoding="utf-8-sig").splitlines()

    assert len(lines) == 1
    assert lines[0].startswith("spotify_id,isrc,title")


@pytest.mark.asyncio
async def test_missing_report_exposes_reason_and_top_candidates(db, track):
    await _add_track(db, track)
    now = utcnow_iso()
    await db.upsert_match_report(
        MatchReport(
            spotify_id=track.spotify_id,
            status="missing",
            reason_code=MatchReason.BELOW_THRESHOLD,
            query="Tame Impala - The Less I Know the Better",
            attempted_sources=("local", "streamrip", "ytdlp"),
            candidates=(
                CandidateReport(
                    video_id="abc123def45",
                    title=track.title,
                    channel=track.artist,
                    duration_s=216.0,
                    score=74.2,
                    rejected="below_threshold",
                ),
            ),
            search_ms=812,
            download_ms=None,
            fingerprint="ytmatch-v1|test",
            created_at=now,
            updated_at=now,
        )
    )

    report = await compute_coverage(db, CHANNEL)
    missing = report.missing[0]

    assert missing.reason_code == "below_threshold"
    assert missing.query == "Tame Impala - The Less I Know the Better"
    assert missing.attempted_sources == ("local", "streamrip", "ytdlp")
    assert missing.candidates[0].score == 74.2
    assert report.metrics is not None
    assert report.metrics.attempted == 1
    assert report.metrics.missing == 1
    assert report.metrics.reason_counts == {"below_threshold": 1}
    assert "Match attempts: 1" in format_coverage(report)


@pytest.mark.asyncio
async def test_metrics_keep_reason_counts_for_missing_only(db, track):
    now = utcnow_iso()
    await db.upsert_match_report(
        MatchReport(
            spotify_id="sp-matched",
            status="matched",
            reason_code=MatchReason.MATCHED,
            created_at=now,
            updated_at=now,
        )
    )
    await db.upsert_match_report(
        MatchReport(
            spotify_id="sp-missing",
            status="missing",
            reason_code=MatchReason.BOT_CHECK,
            created_at=now,
            updated_at=now,
        )
    )

    report = await compute_coverage(db, CHANNEL)

    assert report.metrics is not None
    assert report.metrics.matched == 1
    assert report.metrics.missing == 1
    assert report.metrics.reason_counts == {"bot_check": 1}


@pytest.mark.asyncio
async def test_coverage_metrics_count_http_and_latency(db, track):
    now = utcnow_iso()
    for index, status in enumerate((403, 429)):
        await db.upsert_match_report(
            MatchReport(
                spotify_id=f"sp-{index}",
                status="missing",
                reason_code=MatchReason.DOWNLOAD_FAILED,
                search_ms=100 + index * 100,
                download_ms=500 + index * 500,
                http_status=status,
                created_at=now,
                updated_at=now,
            )
        )

    report = await compute_coverage(db, CHANNEL)
    metrics = report.metrics

    assert metrics is not None
    assert metrics.attempted == 2
    assert metrics.http_403 == 1
    assert metrics.http_429 == 1
    assert metrics.p50_search_ms == 150
    assert metrics.p95_search_ms == 195
    assert metrics.p50_download_ms == 750
