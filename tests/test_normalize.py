"""Unit tests for text normalization and ISRC extraction."""

from spotify_bot.spotify.normalize import extract_isrc, normalize_text


def test_normalize_removes_feat_and_remaster():
    assert (
        normalize_text("Daft Punk feat. Pharrell — Get Lucky (Radio Edit) [Remastered]")
        == "daft punk get lucky"
    )


def test_normalize_lowercases_and_transliterates():
    assert normalize_text("Björk — Jóga") == "bjork joga"


def test_normalize_removes_punctuation_and_collapses_spaces():
    assert normalize_text("  Don't   Stop!! (Me Now?)  ") == "dont stop me now"


def test_normalize_keeps_version_words():
    assert normalize_text("Song (Live)") == "song live"
    assert normalize_text("Song - Acoustic Version") == "song acoustic version"
    assert normalize_text("Song (Extended Mix)") == "song extended mix"


def test_normalize_keeps_version_words_inside_noisy_groups():
    assert normalize_text("Song (Live Remastered)") == "song live"
    assert normalize_text("Song (Acoustic Remastered)") == "song acoustic"
    assert normalize_text("Song (Extended Remaster)") == "song extended"
    assert normalize_text("Song (Live feat. X)") == "song live"


def test_normalize_unbracketed_feat_preserves_following_group():
    assert normalize_text("Song feat. X (Live)") == "song live"
    assert normalize_text("Song feat. X [Extended Mix]") == "song extended mix"
    assert normalize_text("Song feat. X (Deluxe Edition)") == "song deluxe edition"


def test_normalize_handles_featuring_variants():
    assert normalize_text("A ft. B - Song") == "a song"
    assert normalize_text("A featuring B — Song") == "a song"
    assert normalize_text("Song (feat. B)") == "song"


def test_normalize_removes_remaster_year():
    assert normalize_text("Song (2011 Remaster)") == "song"
    assert normalize_text("Song - Remastered 2011") == "song"


def test_normalize_empty_input():
    assert normalize_text("") == ""
    assert normalize_text("  ---  ") == ""


def test_isrc_from_id3_vorbis_mp4():
    assert extract_isrc({"TSRC": "USQE91500001"}) == "USQE91500001"
    assert extract_isrc({"isrc": "USQE91500001"}) == "USQE91500001"
    assert extract_isrc({"----:com.apple.iTunes:ISRC": [b"USQE91500001"]}) == "USQE91500001"


def test_isrc_normalizes_case_and_whitespace():
    assert extract_isrc({"tsrc": " usqe 91500001 "}) == "USQE91500001"
    assert extract_isrc({"ISRC": [b" usqe91500001 "]}) == "USQE91500001"


def test_isrc_absent_or_empty():
    assert extract_isrc({}) is None
    assert extract_isrc({"artist": "Tame Impala"}) is None
    assert extract_isrc({"isrc": ""}) is None
