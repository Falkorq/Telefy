"""Tests for the audio acquirer that verifies provider candidates."""

from __future__ import annotations

from pathlib import Path

from spotify_bot.audio.service import AcquiredAudio, AudioAcquirer
from spotify_bot.models import AudioFile


class FakeProvider:
    """Provider double returning queued paths, or raising queued errors."""

    name = "fake"
    timeout_s = 1

    def __init__(self, *results: Path | Exception) -> None:
        self.results: list[Path | Exception] = list(results)
        self.calls = 0

    async def acquire(self, track):
        self.calls += 1
        if not self.results:
            return None
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _analyzed(
    path: Path,
    track,
    *,
    duration_s: float = 216.0,
    title: str | None = None,
    artist: str | None = None,
    isrc: str | None = None,
) -> AudioFile:
    return AudioFile(
        path=path,
        isrc=isrc,
        title=track.title if title is None else title,
        artist=track.artist if artist is None else artist,
        duration_s=duration_s,
        codec="MP4",
        bitrate=320_000,
        size=path.stat().st_size,
        source="tmp",
    )


async def test_acquirer_uses_existing_matching_file(db, track, audio_file, tmp_path):
    await db.upsert_file(audio_file)
    provider = FakeProvider()
    acquirer = AudioAcquirer(db, [provider], tmp_path)

    result = await acquirer.acquire(track)

    assert result is not None
    assert result.path == audio_file.path
    assert result.file.path == audio_file.path
    assert provider.calls == 0


async def test_acquirer_skips_existing_row_when_file_is_gone(db, track, audio_file, tmp_path, monkeypatch):
    await db.upsert_track(track)
    audio_file.path.unlink()
    await db.upsert_file(audio_file)
    candidate = tmp_path / "download.m4a"
    candidate.write_bytes(b"audio")
    monkeypatch.setattr(
        "spotify_bot.audio.service.analyze_file",
        lambda path: _analyzed(Path(path), track, isrc=track.isrc),
    )
    provider = FakeProvider(candidate)
    acquirer = AudioAcquirer(db, [provider], tmp_path)

    result = await acquirer.acquire(track)

    assert result is not None
    assert result.path == candidate
    assert provider.calls == 1


async def test_acquirer_verifies_candidate_and_upserts(db, track, tmp_path, monkeypatch):
    await db.upsert_track(track)
    candidate = tmp_path / "download.m4a"
    candidate.write_bytes(b"audio")
    monkeypatch.setattr(
        "spotify_bot.audio.service.analyze_file",
        lambda path: _analyzed(Path(path), track, isrc=track.isrc),
    )
    acquirer = AudioAcquirer(db, [FakeProvider(candidate)], tmp_path)

    result = await acquirer.acquire(track)

    assert result == AcquiredAudio(path=candidate, file=result.file)
    assert result.file.matched_spotify_id == track.spotify_id
    assert result.file.source == "fake"
    files = await db.get_files()
    assert [file.path for file in files] == [candidate]
    assert files[0].matched_spotify_id == track.spotify_id


async def test_acquirer_rejects_wrong_duration(db, track, tmp_path, monkeypatch):
    bad = tmp_path / "bad.m4a"
    bad.write_bytes(b"wrong version")
    monkeypatch.setattr(
        "spotify_bot.audio.service.analyze_file",
        lambda path: _analyzed(Path(path), track, duration_s=230.0),
    )
    acquirer = AudioAcquirer(db, [FakeProvider(bad)], tmp_path)

    assert await acquirer.acquire(track) is None

    assert not bad.exists()
    assert await db.get_files() == []


async def test_acquirer_accepts_isrc_match_despite_duration_drift(
    db, track, tmp_path, monkeypatch
):
    await db.upsert_track(track)
    candidate = tmp_path / "download.flac"
    candidate.write_bytes(b"lossless audio")
    monkeypatch.setattr(
        "spotify_bot.audio.service.analyze_file",
        lambda path: _analyzed(Path(path), track, duration_s=230.0, isrc=track.isrc),
    )
    acquirer = AudioAcquirer(db, [FakeProvider(candidate)], tmp_path)

    result = await acquirer.acquire(track)

    assert result is not None
    assert result.path == candidate
    assert result.file.isrc == track.isrc
    assert result.file.matched_spotify_id == track.spotify_id
    files = await db.get_files()
    assert [file.path for file in files] == [candidate]
    assert files[0].matched_spotify_id == track.spotify_id


async def test_acquirer_rejects_unreadable_candidate(db, track, tmp_path, monkeypatch):
    bad = tmp_path / "bad.m4a"
    bad.write_bytes(b"not audio")

    def raise_value_error(path):
        raise ValueError(f"unsupported audio file: {path}")

    monkeypatch.setattr("spotify_bot.audio.service.analyze_file", raise_value_error)
    acquirer = AudioAcquirer(db, [FakeProvider(bad)], tmp_path)

    assert await acquirer.acquire(track) is None

    assert not bad.exists()


async def test_acquirer_falls_through_providers(db, track, tmp_path, monkeypatch):
    first = tmp_path / "first.m4a"
    first.write_bytes(b"first")
    monkeypatch.setattr(
        "spotify_bot.audio.service.analyze_file",
        lambda path: _analyzed(Path(path), track, duration_s=230.0, isrc=None),
    )
    bad_provider = FakeProvider(first)
    missing_provider = FakeProvider()
    acquirer = AudioAcquirer(db, [bad_provider, missing_provider], tmp_path)

    assert await acquirer.acquire(track) is None
    assert bad_provider.calls == 1
    assert missing_provider.calls == 1
    assert not first.exists()


async def test_acquirer_continues_after_provider_error(db, track, tmp_path, monkeypatch):
    await db.upsert_track(track)
    candidate = tmp_path / "download.m4a"
    candidate.write_bytes(b"audio")
    monkeypatch.setattr(
        "spotify_bot.audio.service.analyze_file",
        lambda path: _analyzed(Path(path), track, isrc=track.isrc),
    )
    failing = FakeProvider(RuntimeError("provider crashed"))
    working = FakeProvider(candidate)
    acquirer = AudioAcquirer(db, [failing, working], tmp_path)

    result = await acquirer.acquire(track)

    assert result is not None
    assert result.path == candidate
    assert failing.calls == 1
    assert working.calls == 1


async def test_acquirer_returns_none_when_nothing_matches(db, track, tmp_path):
    acquirer = AudioAcquirer(db, [FakeProvider()], tmp_path)

    assert await acquirer.acquire(track) is None
