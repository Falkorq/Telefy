"""Snapshot for the durable missing report."""

from __future__ import annotations

import json
from pathlib import Path

from spotify_bot.models import (
    CandidateReport,
    MatchReason,
    MatchReport,
    utcnow_iso,
)

FIXTURE = Path(__file__).parent / "fixtures" / "missing_report.json"


def test_missing_report_snapshot():
    now = utcnow_iso()
    report = MatchReport(
        spotify_id="sp-track-1",
        status="missing",
        reason_code=MatchReason.BELOW_THRESHOLD,
        query="Tame Impala - The Less I Know the Better",
        attempted_sources=("local", "streamrip", "ytdlp"),
        candidates=(
            CandidateReport(
                video_id="abc123def45",
                title="The Less I Know the Better (Live)",
                channel="Tame Impala",
                duration_s=421.0,
                score=61.2,
                rejected="below_threshold",
                url="https://www.youtube.com/watch?v=abc123def45",
                signals=("artist_channel",),
                penalties=("live",),
            ),
        ),
        search_ms=812,
        created_at=now,
        updated_at=now,
    )

    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))

    assert report.to_dict(include_timestamps=False) == expected


def test_report_truncates_candidates_to_top_three():
    report = MatchReport(
        spotify_id="sp-x",
        status="missing",
        reason_code=MatchReason.NO_CANDIDATES,
        candidates=tuple(
            CandidateReport(video_id=f"vid{index:08d}", title="Song")
            for index in range(5)
        ),
    )

    assert len(report.to_dict(include_timestamps=False)["candidates"]) == 3
