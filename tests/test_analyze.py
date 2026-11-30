"""Unit tests for audio file analysis."""

from pathlib import Path

import pytest
from mutagen.id3 import ID3, TALB, TDRC, TIT2, TPE1, TSRC

from spotify_bot.audio.analyze import analyze_file

# A valid MPEG-1 Layer III frame header (128 kbps, 44.1 kHz) plus padding.
_MP3_FRAME = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\x00" * 413


def _write_mp3(path: Path, *, tags: bool = True) -> Path:
    path.write_bytes(_MP3_FRAME * 40)
    if tags:
        id3 = ID3()
        id3.add(TIT2(encoding=3, text="The Less I Know the Better"))
        id3.add(TPE1(encoding=3, text="Tame Impala"))
        id3.add(TALB(encoding=3, text="Currents"))
        id3.add(TDRC(encoding=3, text="2015"))
        id3.add(TSRC(encoding=3, text="USQE91500001"))
        id3.save(path)
    return path


def test_analyze_file_reads_tags_and_stream_info(tmp_path):
    path = _write_mp3(tmp_path / "track.mp3")

    audio_file = analyze_file(path)

    assert audio_file.path == path
    assert audio_file.title == "The Less I Know the Better"
    assert audio_file.artist == "Tame Impala"
    assert audio_file.isrc == "USQE91500001"
    assert audio_file.duration_s == pytest.approx(1.04, abs=0.05)
    assert audio_file.codec == "MP3"
    assert audio_file.bitrate == 128_000
    assert audio_file.sample_rate == 44_100
    assert audio_file.size == path.stat().st_size
    assert audio_file.source == "local"
    assert audio_file.deleted_at is None
    assert audio_file.created_at


def test_analyze_file_without_tags(tmp_path):
    path = _write_mp3(tmp_path / "bare.mp3", tags=False)

    audio_file = analyze_file(path, source="manual")

    assert audio_file.source == "manual"
    assert audio_file.title is None
    assert audio_file.artist is None
    assert audio_file.isrc is None
    assert audio_file.duration_s is not None


def test_analyze_file_rejects_non_audio(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("not audio", encoding="utf-8")

    with pytest.raises(ValueError, match="unsupported audio file"):
        analyze_file(path)
