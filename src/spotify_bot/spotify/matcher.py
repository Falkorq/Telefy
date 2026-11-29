"""The matching cascade: ISRC, normalized metadata, then fuzzy + duration."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum

from rapidfuzz import fuzz

from ..models import AudioFile, Track
from .normalize import normalize_isrc, normalize_text

FUZZY_THRESHOLD = 90.0
MAX_DURATION_DIFF_S = 3.0

_ARTIST_SEPARATOR = re.compile(
    r"\s*(?:,|&|;|/|\b(?:feat|ft|featuring)\b\.?)\s*",
    re.IGNORECASE,
)
_VERSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("live", re.compile(r"\blive\b")),
    ("acoustic", re.compile(r"\bacoustic\b")),
    ("extended", re.compile(r"\bextended\b")),
    ("remix", re.compile(r"\b(?:remix|remixed|rmx)\b")),
    ("instrumental", re.compile(r"\binstrumental\b")),
)


class MatchStep(Enum):
    """Which level of the cascade produced a match."""

    ISRC = "isrc"
    NORMALIZED = "normalized"
    FUZZY = "fuzzy"


@dataclass(frozen=True)
class MatchResult:
    step: MatchStep
    score: float
    duration_diff_s: float | None
    file: AudioFile


def match_file(track: Track, file: AudioFile) -> MatchResult | None:
    """Match one Spotify track against one analyzed file."""
    duration_diff = duration_diff_s(track, file)
    track_isrc = normalize_isrc(track.isrc)
    file_isrc = normalize_isrc(file.isrc)
    if track_isrc and file_isrc and track_isrc == file_isrc:
        return MatchResult(MatchStep.ISRC, 100.0, duration_diff, file)

    # A studio track must not be covered by a live/acoustic/remix file (or
    # vice versa) just because the fuzzy score is high.
    if _version_tokens(track.title) != _version_tokens(file.title or ""):
        return None

    if _normalized_metadata_equal(track, file):
        return MatchResult(MatchStep.NORMALIZED, 100.0, duration_diff, file)

    score = candidate_score(track, file)
    if (
        score >= FUZZY_THRESHOLD
        and duration_diff is not None
        and duration_diff <= MAX_DURATION_DIFF_S
    ):
        return MatchResult(MatchStep.FUZZY, score, duration_diff, file)

    return None


def best_match(track: Track, files: Iterable[AudioFile]) -> MatchResult | None:
    """Pick the strongest result, breaking ties by file path for stability."""
    results = [result for file in files if (result := match_file(track, file)) is not None]
    if not results:
        return None
    return min(
        results,
        key=lambda result: (
            -_STEP_RANK[result.step],
            -result.score,
            str(result.file.path),
        ),
    )


def candidate_score(track: Track, file: AudioFile) -> float:
    """Fuzzy score for the combined artist + title strings."""
    track_text = normalize_text(f"{track.artist} {track.title}")
    file_text = normalize_text(f"{file.artist or ''} {file.title or ''}")
    return float(fuzz.token_set_ratio(track_text, file_text))


def duration_diff_s(track: Track, file: AudioFile) -> float | None:
    """Absolute duration difference in seconds, or ``None`` if unknown."""
    if track.duration_ms is None or file.duration_s is None:
        return None
    return abs(track.duration_ms / 1000.0 - file.duration_s)


def _normalized_metadata_equal(track: Track, file: AudioFile) -> bool:
    title = normalize_text(track.title)
    file_title = normalize_text(file.title or "")
    if not title or title != file_title:
        return False
    return bool(_artist_aliases(track.artist) & _artist_aliases(file.artist or ""))


def _version_tokens(title: str) -> frozenset[str]:
    normalized = normalize_text(title)
    return frozenset(
        name for name, pattern in _VERSION_PATTERNS if pattern.search(normalized)
    )


def _artist_aliases(artist: str) -> set[str]:
    aliases = {normalize_text(artist)}
    aliases.update(normalize_text(part) for part in _ARTIST_SEPARATOR.split(artist))
    aliases.discard("")
    return aliases


_STEP_RANK: Mapping[MatchStep, int] = {
    MatchStep.ISRC: 3,
    MatchStep.NORMALIZED: 2,
    MatchStep.FUZZY: 1,
}
