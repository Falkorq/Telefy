"""Candidate search scoring for YouTube/yt-dlp acquisitions.

The score is deliberately additive: channel badges (Topic, VEVO, label
``Provided to YouTube``) are signals, not an ``official`` boolean. Duration is
a band, and the configured tolerance is a maximum, never a replacement for the
title/artist gate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Final

from rapidfuzz import fuzz

from ..models import CandidateReport, MatchReason, Track
from ..spotify.normalize import normalize_text

SCORING_VERSION: Final = "ytmatch-v1"
MIN_TITLE_SCORE: Final = 75.0
MIN_ARTIST_SCORE: Final = 45.0
STRONG_DURATION_S: Final = 3.0
MAX_DURATION_S: Final = 8.0
MAX_OFFICIAL_BONUS: Final = 10.0
REVIEW_MIN_SCORE: Final = 65.0
REVIEW_MAX_DURATION_S: Final = 20.0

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
_PENALTY_PATTERNS: tuple[tuple[str, float, re.Pattern[str]], ...] = (
    ("cover", 35.0, re.compile(r"\bcover\b")),
    ("live", 40.0, re.compile(r"\blive\b")),
    ("remix", 35.0, re.compile(r"\b(?:remix|remixed|rmx)\b")),
    ("acoustic", 20.0, re.compile(r"\bacoustic\b")),
    ("instrumental", 20.0, re.compile(r"\binstrumental\b")),
    ("karaoke", 45.0, re.compile(r"\bkaraoke\b")),
    ("sped_up", 45.0, re.compile(r"\b(?:sped\s*up|speed\s*up|nightcore)\b")),
    ("8d", 45.0, re.compile(r"\b8d\b")),
    ("reaction", 40.0, re.compile(r"\breaction\b")),
)
_TITLE_NOISE = re.compile(
    r"\b(?:official|music|video|audio|lyrics?|visuali[sz]er|hd|hq|4k|m/v|mv)\b"
)

_TITLE_WEIGHT: Final = 0.55
_ARTIST_WEIGHT: Final = 0.25
_DURATION_WEIGHT: Final = 0.20


@dataclass(frozen=True, kw_only=True)
class YouTubeCandidate:
    """One raw result from a flat YouTube search."""

    video_id: str
    title: str
    channel: str | None = None
    uploader: str | None = None
    duration_s: float | None = None
    description: str | None = None
    live_status: str | None = None
    channel_verified: bool = False
    url: str | None = None

    @property
    def display_channel(self) -> str | None:
        return self.channel or self.uploader


@dataclass(frozen=True, kw_only=True)
class ScoredCandidate:
    """A candidate plus the transparent components of its score."""

    candidate: YouTubeCandidate
    title_score: float
    artist_score: float
    duration_score: float
    official_bonus: float
    penalty: float
    score: float
    signals: tuple[str, ...]
    penalties: tuple[str, ...]
    rejected: str | None = None

    @property
    def accepted(self) -> bool:
        return self.rejected is None

    def to_report(self) -> CandidateReport:
        return CandidateReport(
            video_id=self.candidate.video_id,
            title=self.candidate.title,
            channel=self.candidate.display_channel,
            duration_s=self.candidate.duration_s,
            score=round(self.score, 1),
            rejected=self.rejected,
            url=self.candidate.url,
            signals=self.signals,
            penalties=self.penalties,
        )


@dataclass(frozen=True, kw_only=True)
class CandidateSelection:
    best: ScoredCandidate | None
    review: ScoredCandidate | None
    ranked: tuple[ScoredCandidate, ...]
    reason: MatchReason | None

    @property
    def top(self) -> tuple[ScoredCandidate, ...]:
        return self.ranked[:3]


_EDIT_SUFFIX = re.compile(
    r"\s+-\s+(?:slowed|super\s+slowed|sped\s*up|speed\s*up|nightcore|8d|reverb)\b.*$",
    re.IGNORECASE,
)


def candidate_query(track: Track) -> str:
    """The stable YouTube search query for a Spotify track."""
    artist = track.artist.strip()
    title = track.title.strip()
    if artist and title:
        return f"{artist} - {title}"
    return artist or title


def candidate_queries(track: Track) -> tuple[str, ...]:
    """Useful search variants for edits and oddly tagged uploads.

    The primary query stays exact. If YouTube has no result for a
    ``- Slowed``/``- Sped Up`` suffix, retry the base title and the
    artist+title form before declaring the track missing.
    """
    artist = " ".join(track.artist.replace(",", " ").split())
    title = " ".join(track.title.split())
    base_title = _EDIT_SUFFIX.sub("", title).strip()
    variants = [
        candidate_query(track),
        f"{artist} {title}".strip(),
        base_title,
        f"{artist} {base_title}".strip(),
    ]
    result: list[str] = []
    seen: set[str] = set()
    for value in variants:
        key = value.casefold()
        if value and key not in seen:
            result.append(value)
            seen.add(key)
    return tuple(result)


def score_candidate(
    track: Track,
    candidate: YouTubeCandidate,
    *,
    duration_tolerance_s: float,
    min_score: float,
) -> ScoredCandidate:
    """Score one candidate against a Spotify track."""
    title_score = _title_similarity(track, candidate.title)
    artist_score = _artist_similarity(track.artist, candidate.display_channel)
    duration_diff = _duration_diff(track, candidate.duration_s)
    duration_score, duration_rejected = _duration_score(
        duration_diff, duration_tolerance_s
    )

    signals, official_bonus = _official_signals(candidate, artist_score)
    penalties, penalty = _penalties(track, candidate)
    score = (
        _TITLE_WEIGHT * title_score
        + _ARTIST_WEIGHT * artist_score
        + _DURATION_WEIGHT * duration_score
        + official_bonus
        - penalty
    )
    score = max(0.0, min(100.0, score))

    rejected = duration_rejected
    if rejected is None and title_score < MIN_TITLE_SCORE:
        rejected = "below_threshold"
    # Slowed/sped-up reuploads often live on aggregator channels. An exact
    # title plus a strong duration match is enough; cover/live penalties still
    # keep wrong versions below the score threshold.
    strong_identity = (
        title_score >= 95.0
        and duration_diff is not None
        and duration_diff <= STRONG_DURATION_S
    )
    if (
        rejected is None
        and artist_score < MIN_ARTIST_SCORE
        and official_bonus < 5.0
        and not strong_identity
    ):
        rejected = "below_threshold"
    if rejected is None and score < min_score:
        rejected = "below_threshold"

    return ScoredCandidate(
        candidate=candidate,
        title_score=title_score,
        artist_score=artist_score,
        duration_score=duration_score,
        official_bonus=official_bonus,
        penalty=penalty,
        score=score,
        signals=signals,
        penalties=penalties,
        rejected=rejected,
    )


def select_candidate(
    track: Track,
    candidates: list[YouTubeCandidate],
    *,
    duration_tolerance_s: float,
    min_score: float,
) -> CandidateSelection:
    """Rank candidates and pick the best one that passed every gate."""
    scored = [
        score_candidate(
            track,
            candidate,
            duration_tolerance_s=duration_tolerance_s,
            min_score=min_score,
        )
        for candidate in candidates
    ]
    ranked = tuple(
        sorted(
            scored,
            key=lambda item: (
                not item.accepted,
                -item.score,
                _duration_sort_key(track, item.candidate.duration_s),
                item.candidate.video_id,
            ),
        )
    )
    best = next((item for item in ranked if item.accepted), None)
    review = None
    if best is None:
        review = next((item for item in ranked if _reviewable(track, item)), None)
    reason: MatchReason | None = None
    if best is None:
        if not ranked:
            reason = MatchReason.NO_CANDIDATES
        elif all(item.rejected == "duration_mismatch" for item in ranked):
            reason = MatchReason.DURATION_MISMATCH
        else:
            reason = MatchReason.BELOW_THRESHOLD
    return CandidateSelection(
        best=best, review=review, ranked=ranked, reason=reason
    )


def _reviewable(track: Track, item: ScoredCandidate) -> bool:
    if item.title_score < 70.0 or item.score < REVIEW_MIN_SCORE:
        return False
    diff = _duration_diff(track, item.candidate.duration_s)
    return diff is None or diff <= REVIEW_MAX_DURATION_S


def rescore_candidate(
    track: Track,
    scored: ScoredCandidate,
    *,
    duration_tolerance_s: float,
    min_score: float,
) -> ScoredCandidate:
    """Re-score after a full-info lookup filled in duration/channel fields."""
    return score_candidate(
        track,
        scored.candidate,
        duration_tolerance_s=duration_tolerance_s,
        min_score=min_score,
    )


def with_details(
    candidate: YouTubeCandidate, details: dict[str, object]
) -> YouTubeCandidate:
    """Merge a full-info payload into a flat search candidate."""
    duration = _as_float(details.get("duration"))
    description = _as_str(details.get("description"))
    channel = _as_str(details.get("channel")) or candidate.channel
    uploader = _as_str(details.get("uploader")) or candidate.uploader
    live_status = _as_str(details.get("live_status")) or candidate.live_status
    verified = bool(details.get("channel_is_verified", candidate.channel_verified))
    return replace(
        candidate,
        duration_s=duration if duration is not None else candidate.duration_s,
        description=description if description is not None else candidate.description,
        channel=channel,
        uploader=uploader,
        live_status=live_status,
        channel_verified=verified,
    )


def _title_similarity(track: Track, candidate_title: str) -> float:
    target = normalize_text(track.title)
    candidate = _clean_title(candidate_title)
    if not target or not candidate:
        return 0.0
    direct = float(fuzz.token_set_ratio(target, candidate))
    combined = float(
        fuzz.token_set_ratio(
            normalize_text(f"{track.artist} {track.title}"),
            normalize_text(candidate_title),
        )
    )
    return max(direct, combined)


def _artist_similarity(artist: str, channel: str | None) -> float:
    target_aliases = _artist_aliases(artist)
    channel_text = normalize_text(channel or "")
    if not target_aliases or not channel_text:
        return 0.0
    channel_aliases = _artist_aliases(channel or "")
    best = 0.0
    for target in target_aliases:
        for alias in channel_aliases:
            best = max(best, float(fuzz.token_set_ratio(target, alias)))
    # Artist channels are often written without spaces ("KateBushMusic").
    compact_channel = channel_text.replace(" ", "")
    for target in target_aliases:
        compact_target = target.replace(" ", "")
        if len(compact_target) < 4:
            continue
        if compact_channel == compact_target:
            best = max(best, 100.0)
        elif compact_channel.startswith(compact_target):
            best = max(best, 95.0)
    return best


def _artist_aliases(artist: str) -> set[str]:
    aliases = {normalize_text(artist)}
    aliases.update(normalize_text(part) for part in _ARTIST_SEPARATOR.split(artist))
    aliases.discard("")
    return aliases


def _duration_diff(track: Track, candidate_duration: float | None) -> float | None:
    if track.duration_ms is None or candidate_duration is None:
        return None
    return abs(track.duration_ms / 1000.0 - candidate_duration)


def _duration_score(
    diff: float | None, tolerance_s: float
) -> tuple[float, str | None]:
    if diff is None:
        return 0.0, None
    if diff > MAX_DURATION_S:
        return 0.0, "duration_mismatch"
    if diff > tolerance_s:
        return 60.0, "duration_mismatch"
    if diff <= STRONG_DURATION_S:
        return 100.0, None
    return 60.0, None


def _duration_sort_key(track: Track, candidate_duration: float | None) -> float:
    diff = _duration_diff(track, candidate_duration)
    return diff if diff is not None else float("inf")


def _official_signals(
    candidate: YouTubeCandidate, artist_score: float
) -> tuple[tuple[str, ...], float]:
    signals: list[str] = []
    bonus = 0.0
    channel = normalize_text(candidate.display_channel or "")
    if artist_score >= 90.0:
        signals.append("artist_channel")
        bonus += 2.0
    if channel.endswith(" topic") or channel == "topic":
        signals.append("topic")
        bonus += 6.0
    if "vevo" in channel:
        signals.append("vevo")
        bonus += 5.0
    if "provided to youtube by" in (candidate.description or "").casefold():
        signals.append("provided_by")
        bonus += 5.0
    if candidate.channel_verified:
        signals.append("verified")
        bonus += 2.0
    title = normalize_text(candidate.title)
    if "official audio" in title or "official video" in title:
        signals.append("official_title")
        bonus += 2.0
    return tuple(signals), min(MAX_OFFICIAL_BONUS, bonus)


def _penalties(
    track: Track, candidate: YouTubeCandidate
) -> tuple[tuple[str, ...], float]:
    raw = normalize_text(
        " ".join(
            part
            for part in (candidate.title, candidate.channel, candidate.description)
            if part
        )
    )
    track_text = normalize_text(track.title)
    names: list[str] = []
    total = 0.0
    for name, amount, pattern in _PENALTY_PATTERNS:
        if pattern.search(raw) and not pattern.search(track_text):
            names.append(name)
            total += amount

    track_versions = _version_tokens(track.title)
    candidate_versions = _version_tokens(candidate.title)
    for version in sorted(candidate_versions - track_versions):
        if version not in names:
            names.append(version)
            total += 30.0
    for version in sorted(track_versions - candidate_versions):
        if version not in names:
            names.append(f"missing_{version}")
            total += 30.0

    if (
        candidate.live_status in {"is_live", "is_upcoming"}
        and "live" not in track_versions
        and "live_stream" not in names
    ):
        names.append("live_stream")
        total += 50.0
    return tuple(names), min(100.0, total)


def _version_tokens(title: str) -> frozenset[str]:
    normalized = normalize_text(title)
    return frozenset(
        name for name, pattern in _VERSION_PATTERNS if pattern.search(normalized)
    )


def _clean_title(value: str) -> str:
    return " ".join(_TITLE_NOISE.sub(" ", normalize_text(value)).split())


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _as_str(value: object) -> str | None:
    return str(value) if isinstance(value, str) and value else None
