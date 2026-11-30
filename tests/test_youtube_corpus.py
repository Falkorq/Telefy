"""Fixed-corpus metric: first-result baseline vs scored selection."""

from __future__ import annotations

import json
from pathlib import Path

from spotify_bot.audio.youtube_match import (
    YouTubeCandidate,
    select_candidate,
)
from spotify_bot.models import Track

CORPUS = Path(__file__).parent / "fixtures" / "ytdlp_corpus.json"


def _load() -> list[dict[str, object]]:
    return json.loads(CORPUS.read_text(encoding="utf-8"))


def test_fixed_corpus_improves_selection_and_removes_wrong_matches():
    cases = _load()
    positive = [case for case in cases if case["expected"] is not None]
    baseline_correct = 0
    scored_correct = 0

    for case in cases:
        track_data = case["track"]
        assert isinstance(track_data, dict)
        track = Track(
            spotify_id=str(case["name"]),
            title=str(track_data["title"]),
            artist=str(track_data["artist"]),
            duration_ms=int(track_data["duration_ms"]),
        )
        candidates = [
            YouTubeCandidate(**item)
            for item in case["candidates"]
            if isinstance(item, dict)
        ]
        expected = case["expected"]

        baseline = candidates[0].video_id if candidates else None
        selection = select_candidate(
            track,
            candidates,
            duration_tolerance_s=5.0,
            min_score=80.0,
        )
        scored = selection.best.candidate.video_id if selection.best else None

        if expected is not None and baseline == expected:
            baseline_correct += 1
        if expected is not None and scored == expected:
            scored_correct += 1

    total = len(positive)
    assert baseline_correct == 2
    assert scored_correct == total
    assert total - baseline_correct == 3
