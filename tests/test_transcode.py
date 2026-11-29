"""Tests for transcoding, tagging and quality labels."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4

from spotify_bot.audio import transcode
from spotify_bot.audio.analyze import analyze_file
from spotify_bot.audio.transcode import (
    AudioTooLarge,
    ensure_playable_audio,
    quality_label,
    run_command,
    tag_audio,
)
from spotify_bot.models import AudioFile

# A valid MPEG-1 Layer III frame header (128 kbps, 44.1 kHz) plus padding.
_MP3_FRAME = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\x00" * 413


def _write_mp3(path: Path) -> Path:
    path.write_bytes(_MP3_FRAME * 40)
    return path


def _analyzed(path: Path, *, codec: str, bitrate: int) -> AudioFile:
    return AudioFile(
        path=path,
        codec=codec,
        bitrate=bitrate,
        size=path.stat().st_size,
    )


@pytest.mark.parametrize(
    ("codec", "bitrate", "expected"),
    [
        ("aac", 320_000, "AAC 320"),
        ("AAC", 256_000, "AAC 256"),
        ("MP4", 320_000, "AAC 320"),
        ("mp3", 320_000, "MP3 320"),
        ("MP3", 192_000, "MP3 192"),
        ("flac", 900_000, None),
        ("aac", None, None),
        ("", 320_000, None),
    ],
)
def test_quality_label(tmp_path, codec, bitrate, expected):
    file = AudioFile(path=tmp_path / "song.m4a", codec=codec, bitrate=bitrate)

    assert quality_label(file) == expected


async def test_ensure_playable_keeps_high_bitrate_mp3(tmp_path, monkeypatch):
    src = _write_mp3(tmp_path / "song.mp3")
    monkeypatch.setattr(transcode, "analyze_file", lambda path: _analyzed(path, codec="MP3", bitrate=320_000))

    async def fail(*args, **kwargs):
        raise AssertionError("ffmpeg must not run for an acceptable source")

    monkeypatch.setattr(transcode, "run_command", fail)

    assert await ensure_playable_audio(src, max_mb=10) == src


async def test_ensure_playable_keeps_high_bitrate_m4a(tmp_path, monkeypatch):
    src = tmp_path / "song.m4a"
    src.write_bytes(b"m4a")
    monkeypatch.setattr(transcode, "analyze_file", lambda path: _analyzed(path, codec="MP4", bitrate=256_000))

    async def fail(*args, **kwargs):
        raise AssertionError("ffmpeg must not run for an acceptable source")

    monkeypatch.setattr(transcode, "run_command", fail)

    assert await ensure_playable_audio(src, max_mb=10) == src


async def test_ensure_playable_transcodes_low_bitrate_to_aac320(tmp_path, monkeypatch):
    src = _write_mp3(tmp_path / "song.mp3")
    monkeypatch.setattr(transcode, "analyze_file", lambda path: _analyzed(path, codec="MP3", bitrate=128_000))
    calls: list[list[str]] = []

    async def fake_run(args, timeout_s):
        calls.append(args)
        Path(args[-1]).write_bytes(b"transcoded")
        return 0, "", ""

    monkeypatch.setattr(transcode, "run_command", fake_run)

    result = await ensure_playable_audio(src, max_mb=10)

    assert result == tmp_path / "song.aac320.m4a"
    assert result.read_bytes() == b"transcoded"
    assert src.exists()
    assert calls[0][0] == "ffmpeg"
    assert "-vn" in calls[0]
    assert calls[0][calls[0].index("-c:a") + 1] == "aac"
    assert calls[0][calls[0].index("-b:a") + 1] == "320k"
    assert calls[0][calls[0].index("-movflags") + 1] == "+faststart"


async def test_ensure_playable_transcodes_flac_even_when_small(tmp_path, monkeypatch):
    src = tmp_path / "song.flac"
    src.write_bytes(b"fLaC")
    monkeypatch.setattr(transcode, "analyze_file", lambda path: _analyzed(path, codec="FLAC", bitrate=900_000))

    async def fake_run(args, timeout_s):
        Path(args[-1]).write_bytes(b"transcoded")
        return 0, "", ""

    monkeypatch.setattr(transcode, "run_command", fake_run)

    result = await ensure_playable_audio(src, max_mb=10)

    assert result.name == "song.aac320.m4a"
    assert result.suffix == ".m4a"


async def test_ensure_playable_lowers_bitrate_over_limit(tmp_path, monkeypatch):
    src = _write_mp3(tmp_path / "song.mp3")
    monkeypatch.setattr(transcode, "analyze_file", lambda path: _analyzed(path, codec="MP3", bitrate=128_000))
    max_bytes = 1024 * 1024
    bitrates: list[int] = []

    async def fake_run(args, timeout_s):
        bitrate = int(args[args.index("-b:a") + 1].removesuffix("k"))
        bitrates.append(bitrate)
        size = max_bytes + 1 if bitrate == 320 else 10
        Path(args[-1]).write_bytes(b"x" * size)
        return 0, "", ""

    monkeypatch.setattr(transcode, "run_command", fake_run)

    result = await ensure_playable_audio(src, max_mb=1)

    assert bitrates == [320, 256]
    assert result.name == "song.aac256.m4a"
    assert not (tmp_path / "song.aac320.m4a").exists()


async def test_ensure_playable_raises_when_still_too_large(tmp_path, monkeypatch):
    src = _write_mp3(tmp_path / "song.mp3")
    monkeypatch.setattr(transcode, "analyze_file", lambda path: _analyzed(path, codec="MP3", bitrate=128_000))
    max_bytes = 1024 * 1024
    bitrates: list[int] = []

    async def fake_run(args, timeout_s):
        bitrate = int(args[args.index("-b:a") + 1].removesuffix("k"))
        bitrates.append(bitrate)
        Path(args[-1]).write_bytes(b"x" * (max_bytes + 1))
        return 0, "", ""

    monkeypatch.setattr(transcode, "run_command", fake_run)

    with pytest.raises(AudioTooLarge):
        await ensure_playable_audio(src, max_mb=1)

    assert bitrates == [320, 256, 192, 128]


async def test_ensure_playable_honours_target_bitrate(tmp_path, monkeypatch):
    src = _write_mp3(tmp_path / "song.mp3")
    monkeypatch.setattr(transcode, "analyze_file", lambda path: _analyzed(path, codec="MP3", bitrate=128_000))
    max_bytes = 1024 * 1024
    bitrates: list[int] = []

    async def fake_run(args, timeout_s):
        bitrate = int(args[args.index("-b:a") + 1].removesuffix("k"))
        bitrates.append(bitrate)
        Path(args[-1]).write_bytes(b"x" * (max_bytes + 1))
        return 0, "", ""

    monkeypatch.setattr(transcode, "run_command", fake_run)

    with pytest.raises(AudioTooLarge):
        await ensure_playable_audio(src, max_mb=1, target_bitrate=256)

    assert bitrates == [256, 192, 128]


async def test_ensure_playable_raises_on_ffmpeg_failure(tmp_path, monkeypatch):
    src = _write_mp3(tmp_path / "song.mp3")
    monkeypatch.setattr(transcode, "analyze_file", lambda path: _analyzed(path, codec="MP3", bitrate=128_000))

    async def fake_run(args, timeout_s):
        return 1, "", "ffmpeg exploded"

    monkeypatch.setattr(transcode, "run_command", fake_run)

    with pytest.raises(RuntimeError, match="ffmpeg exploded"):
        await ensure_playable_audio(src, max_mb=10)


def test_tag_audio_mp3(tmp_path, track):
    path = _write_mp3(tmp_path / "song.mp3")

    tag_audio(path, track)

    tags = ID3(path)
    assert str(tags["TIT2"]) == track.title
    assert str(tags["TPE1"]) == track.artist
    assert str(tags["TALB"]) == track.album
    assert str(tags["TDRC"]) == "2015"
    assert str(tags["TSRC"]) == track.isrc


def test_tag_audio_mp4(tmp_path, track, monkeypatch):
    fake = MP4()
    fake.tags = {}
    fake.save = lambda: None
    monkeypatch.setattr(transcode.mutagen, "File", lambda path: fake)

    tag_audio(tmp_path / "song.m4a", track)

    assert fake.tags["\xa9nam"] == [track.title]
    assert fake.tags["\xa9ART"] == [track.artist]
    assert fake.tags["\xa9alb"] == [track.album]
    assert fake.tags["\xa9day"] == ["2015"]
    assert bytes(fake.tags["----:com.apple.iTunes:ISRC"][0]) == track.isrc.encode()


def test_tag_audio_vorbis(tmp_path, track, monkeypatch):
    fake = FLAC()
    fake.tags = {}
    fake.save = lambda: None
    monkeypatch.setattr(transcode.mutagen, "File", lambda path: fake)

    tag_audio(tmp_path / "song.flac", track)

    assert fake.tags["title"] == [track.title]
    assert fake.tags["artist"] == [track.artist]
    assert fake.tags["album"] == [track.album]
    assert fake.tags["date"] == ["2015"]
    assert fake.tags["isrc"] == [track.isrc]


def test_tag_audio_never_raises(tmp_path, track):
    path = tmp_path / "notes.txt"
    path.write_text("not audio", encoding="utf-8")

    tag_audio(path, track)

    assert path.exists()


async def test_run_command_captures_stdout():
    code, stdout, stderr = await run_command(
        [sys.executable, "-c", "print('hello from subprocess')"], timeout_s=30
    )

    assert code == 0
    assert "hello from subprocess" in stdout
    assert stderr == ""


async def test_run_command_times_out():
    code, _stdout, stderr = await run_command(
        [sys.executable, "-c", "import time; time.sleep(10)"], timeout_s=1
    )

    assert code != 0
    assert "timed out" in stderr.lower()


def test_mp3_helper_is_recognized(tmp_path):
    """Guard the hand-built MP3 fixture so tag tests fail for the right reason."""

    path = _write_mp3(tmp_path / "song.mp3")

    assert MP3(path).info.length == pytest.approx(1.04, abs=0.05)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_ensure_playable_with_real_ffmpeg(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    src = tmp_path / "tone.wav"
    code, _, stderr = await run_command(
        [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            str(src),
        ],
        timeout_s=60,
    )
    assert code == 0, stderr

    result = await ensure_playable_audio(src, max_mb=10)

    assert result.suffix == ".m4a"
    assert result.exists()
    info = analyze_file(result)
    assert info.codec in {"MP4", "AAC"}
    assert info.bitrate is not None
    assert info.bitrate >= 192_000

