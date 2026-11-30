"""Fixed-corpus benchmark for the YouTube candidate scorer.

Usage:
    python scripts/match_benchmark.py [tests/fixtures/ytdlp_corpus.json]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from spotify_bot.audio.youtube_match import YouTubeCandidate, select_candidate
from spotify_bot.models import Track

DEFAULT_CORPUS = ROOT / "tests" / "fixtures" / "ytdlp_corpus.json"


def benchmark(path: Path) -> dict[str, float | int]:
    cases = json.loads(path.read_text(encoding="utf-8"))
    positive = [case for case in cases if case.get("expected") is not None]
    baseline_correct = 0
    scored_correct = 0
    for case in positive:
        track_data = case["track"]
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
        baseline_correct += int(baseline == expected)
        scored_correct += int(scored == expected)

    total = len(positive)
    return {
        "cases": len(cases),
        "positive": total,
        "baseline_correct": baseline_correct,
        "baseline_accuracy": baseline_correct / total if total else 0.0,
        "baseline_wrong_rate": (total - baseline_correct) / total if total else 0.0,
        "scored_correct": scored_correct,
        "scored_accuracy": scored_correct / total if total else 0.0,
        "scored_wrong_rate": (total - scored_correct) / total if total else 0.0,
    }


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CORPUS
    result = benchmark(path)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
