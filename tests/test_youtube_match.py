"""Unit tests for the pre-download YouTube candidate score."""

from dataclasses import replace

import pytest

from spotify_bot.audio.youtube_match import (
    YouTubeCandidate,
    candidate_queries,
    candidate_query,
    score_candidate,
    select_candidate,
)


def _candidate(**overrides) -> YouTubeCandidate:
    values = {
        "video_id": "abc123def45",
        "title": "The Less I Know the Better",
        "channel": "Tame Impala",
        "duration_s": 216.0,
        "url": "https://www.youtube.com/watch?v=abc123def45",
    }
    values.update(overrides)
    return YouTubeCandidate(**values)


def _score(track, candidate, *, tolerance=5.0, min_score=80.0):
    return score_candidate(
        track,
        candidate,
        duration_tolerance_s=tolerance,
        min_score=min_score,
    )


def test_exact_match_is_accepted(track):
    scored = _score(track, _candidate())

    assert scored.accepted
    assert scored.title_score == pytest.approx(100)
    assert scored.artist_score == pytest.approx(100)
    assert scored.score >= 95


def test_cover_is_rejected(track):
    scored = _score(
        track,
        _candidate(
            title="The Less I Know the Better (Cover)",
            channel="Some Cover Band",
        ),
    )

    assert not scored.accepted
    assert "cover" in scored.penalties


def test_live_version_is_rejected(track):
    scored = _score(
        track,
        _candidate(title="The Less I Know the Better (Live at Glastonbury)"),
    )

    assert not scored.accepted
    assert "live" in scored.penalties


def test_remix_and_karaoke_are_rejected(track):
    for marker in ("Remix", "Karaoke", "Sped Up", "Nightcore", "8D", "Reaction"):
        scored = _score(
            track,
            _candidate(title=f"{track.title} ({marker})"),
        )
        assert not scored.accepted, marker


def test_wrong_duration_is_hard_rejected(track):
    scored = _score(track, _candidate(duration_s=240.0))

    assert not scored.accepted
    assert scored.rejected == "duration_mismatch"


def test_acceptable_band_respects_configured_tolerance(track):
    # Five seconds is inside the 3..8 band, but only accepted when the
    # opt-in yt-dlp tolerance covers it.
    scored_strict = _score(track, _candidate(duration_s=221.0), tolerance=3.0)
    scored_default = _score(track, _candidate(duration_s=221.0), tolerance=5.0)
    scored_max = _score(track, _candidate(duration_s=223.0), tolerance=8.0)

    assert scored_strict.rejected == "duration_mismatch"
    assert scored_default.accepted
    assert scored_max.accepted


def test_exact_title_and_duration_can_accept_an_aggregator_channel(track):
    scored = _score(
        track,
        _candidate(
            title="The Less I Know the Better",
            channel="TikTokTunes",
            duration_s=216.0,
        ),
    )

    assert scored.accepted
    assert scored.artist_score < 45
    assert scored.title_score >= 95


def test_compact_artist_channel_is_recognized(track):
    scored = _score(track, _candidate(channel="TameImpalaMusic"))

    assert scored.artist_score >= 90
    assert "artist_channel" in scored.signals


def test_official_signals_are_additive_not_binary(track):
    plain_artist_channel = _score(track, _candidate(channel="Tame Impala"))
    topic = _score(track, _candidate(channel="Tame Impala - Topic"))
    wrong_artist_vevo = _score(
        track,
        _candidate(
            title="Completely Different Song",
            channel="Another Artist VEVO",
        ),
    )

    assert plain_artist_channel.accepted
    assert "artist_channel" in plain_artist_channel.signals
    assert topic.official_bonus > plain_artist_channel.official_bonus
    assert "topic" in topic.signals
    assert not wrong_artist_vevo.accepted


def test_provided_to_youtube_is_a_signal(track):
    scored = _score(
        track,
        _candidate(
            channel="Tame Impala",
            description="Provided to YouTube by Universal Music Group",
        ),
    )

    assert "provided_by" in scored.signals
    assert scored.official_bonus >= 5


def test_borderline_candidate_is_returned_for_owner_review(track):
    selection = select_candidate(
        track,
        [
            _candidate(
                title=track.title,
                channel="Random Uploads",
                duration_s=220.0,
            )
        ],
        duration_tolerance_s=5.0,
        min_score=80.0,
    )

    assert selection.best is None
    assert selection.review is not None
    assert selection.review.score >= 65
    assert selection.review.title_score >= 70


def test_empty_search_returns_no_candidates(track):
    selection = select_candidate(
        track,
        [],
        duration_tolerance_s=5.0,
        min_score=80.0,
    )

    assert selection.best is None
    assert selection.reason is not None
    assert selection.reason.value == "no_candidates"


def test_best_candidate_is_not_the_first_result(track):
    first = _candidate(
        video_id="first000001",
        title="The Less I Know the Better (Cover)",
        channel="Cover Band",
    )
    best = _candidate(
        video_id="best0000001",
        title="The Less I Know the Better (Official Audio)",
        channel="Tame Impala - Topic",
        description="Provided to YouTube by Universal Music Group",
    )

    selection = select_candidate(
        track,
        [first, best],
        duration_tolerance_s=5.0,
        min_score=80.0,
    )

    assert selection.best is not None
    assert selection.best.candidate.video_id == "best0000001"
    assert len(selection.top) == 2


def test_candidate_query_has_stable_shape(track):
    assert candidate_query(track) == "Tame Impala - The Less I Know the Better"
    assert candidate_query(replace(track, artist="", title="Solo")) == "Solo"


def test_candidate_queries_retry_slowed_edits_without_suffix(track):
    slowed = replace(
        track,
        artist="akiaura, LONOWN",
        title="pussypodium - Slowed",
    )

    queries = candidate_queries(slowed)

    assert queries[0] == "akiaura, LONOWN - pussypodium - Slowed"
    assert "pussypodium" in queries
    assert any("akiaura LONOWN pussypodium" in query for query in queries)
