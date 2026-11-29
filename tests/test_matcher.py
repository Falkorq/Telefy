"""Unit tests for the ISRC -> normalized -> fuzzy matching cascade."""

from dataclasses import replace
from pathlib import Path

import pytest

from spotify_bot.models import AudioFile
from spotify_bot.spotify.matcher import MatchStep, best_match, match_file


def test_isrc_match(track, audio_file):
    result = match_file(track, audio_file)

    assert result is not None
    assert result.step is MatchStep.ISRC
    assert result.score == 100
    assert result.duration_diff_s == pytest.approx(0)
    assert result.file is audio_file


def test_isrc_match_ignores_case_and_spaces(track, audio_file):
    track = replace(track, isrc=" usqe91500001 ")
    file = replace(audio_file, isrc="USQE 91500001")

    result = match_file(track, file)

    assert result is not None
    assert result.step is MatchStep.ISRC


def test_isrc_mismatch_falls_through_to_normalized(track, audio_file):
    track = replace(track, isrc="GBAAA0000001")

    result = match_file(track, audio_file)

    assert result is not None
    assert result.step is MatchStep.NORMALIZED


def test_normalized_ignores_noise_words(track, audio_file):
    track = replace(track, isrc=None)
    file = replace(
        audio_file,
        isrc=None,
        artist="Tame Impala feat. Somebody",
        title="The Less I Know the Better (Remastered 2015)",
    )

    result = match_file(track, file)

    assert result is not None
    assert result.step is MatchStep.NORMALIZED
    assert result.score == 100


def test_normalized_matches_multi_artist_intersection(track, audio_file):
    track = replace(track, isrc=None, artist="Tame Impala, Kevin Parker")
    file = replace(audio_file, isrc=None, artist="Tame Impala")

    result = match_file(track, file)

    assert result is not None
    assert result.step is MatchStep.NORMALIZED


def test_fuzzy_match_within_duration(track, audio_file):
    file = replace(audio_file, isrc=None, title="The Less I Know Better")

    result = match_file(track, file)

    assert result is not None
    assert result.step is MatchStep.FUZZY
    assert result.score >= 90
    assert result.duration_diff_s == pytest.approx(0)


def test_fuzzy_requires_duration(track, audio_file):
    # The shared fixture carries an ISRC and exact title/artist, so clear both
    # to force the fuzzy step before moving the duration out of tolerance.
    file = replace(
        audio_file,
        isrc=None,
        title="The Less I Know Better",
        duration_s=(track.duration_ms or 0) / 1000 + 4,
    )

    assert match_file(track, file) is None


def test_fuzzy_requires_file_duration(track, audio_file):
    file = replace(audio_file, isrc=None, title="The Less I Know Better", duration_s=None)

    assert match_file(track, file) is None


def test_fuzzy_rejects_low_score(track, audio_file):
    file = replace(
        audio_file,
        isrc=None,
        title="Completely Different Song",
        artist="Another Artist",
    )

    assert match_file(track, file) is None


@pytest.mark.parametrize(
    "version",
    ["Live", "Acoustic", "Extended", "Remix", "Instrumental"],
)
def test_version_token_rejects_other_version(track, audio_file, version):
    file = replace(audio_file, isrc=None, title=f"{track.title} ({version})")

    assert match_file(track, file) is None


def test_version_token_allows_same_version(track, audio_file):
    track = replace(track, isrc=None, title=f"{track.title} (Live)")
    file = replace(audio_file, isrc=None, title=f"{audio_file.title} (Live)")

    result = match_file(track, file)

    assert result is not None
    assert result.step is MatchStep.NORMALIZED


def test_unbracketed_feat_does_not_hide_live_version(track, audio_file):
    file = replace(audio_file, isrc=None, title=f"{track.title} feat. X (Live)")

    assert match_file(track, file) is None


def test_isrc_remains_authoritative_over_version_guard(track, audio_file):
    track = replace(track, title=f"{track.title} (Live)")
    file = replace(audio_file, title=track.title.removesuffix(" (Live)"))

    result = match_file(track, file)

    assert result is not None
    assert result.step is MatchStep.ISRC


def test_file_without_metadata_does_not_match(track):
    file = AudioFile(path=Path("empty.mp3"))

    assert match_file(track, file) is None


def test_best_match_prefers_stronger_step(track, audio_file, tmp_path):
    fuzzy = replace(
        audio_file,
        path=tmp_path / "a-fuzzy.mp3",
        isrc=None,
        title="The Less I Know Better",
    )
    normalized = replace(
        audio_file,
        path=tmp_path / "z-normalized.mp3",
        isrc=None,
    )

    result = best_match(track, [fuzzy, normalized])

    assert result is not None
    assert result.step is MatchStep.NORMALIZED


def test_best_match_is_stable_by_path(track, audio_file, tmp_path):
    first = replace(audio_file, path=tmp_path / "a.mp3")
    second = replace(audio_file, path=tmp_path / "z.mp3")

    result = best_match(track, [second, first])

    assert result is not None
    assert result.file.path == tmp_path / "a.mp3"


def test_best_match_without_candidates(track):
    assert best_match(track, []) is None
