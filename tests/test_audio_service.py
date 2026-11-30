"""Tests for the audio acquirer that verifies provider candidates."""

from __future__ import annotations

from pathlib import Path

from spotify_bot.audio.probe import AudioProbe
from spotify_bot.audio.providers.base import ProviderResult
from spotify_bot.audio.service import AcquiredAudio, AudioAcquirer
from spotify_bot.models import AudioFile, CandidateReport, MatchReason, MatchReview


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

    report = await db.get_match_report(track.spotify_id)
    assert report is not None
    assert report.status == "missing"
    assert report.reason_code is MatchReason.NO_CANDIDATES
    assert report.attempted_sources == ("fake",)


class ReportedProvider:
    """Provider double implementing the optional reporting extension."""

    name = "ytdlp"
    timeout_s = 1

    def __init__(
        self,
        path: Path,
        *,
        reason: MatchReason = MatchReason.MATCHED,
        review: bool = False,
        review_id: int | None = None,
        skip_duration_check: bool = False,
    ):
        self.path = path
        self.reason = reason
        self.review = review
        self.review_id = review_id
        self.skip_duration_check = skip_duration_check

    async def acquire(self, track):
        return self.path if self.reason is MatchReason.MATCHED else None

    async def acquire_result(self, track):
        candidate = CandidateReport(
            video_id="abc123def45",
            title=track.title,
            channel=track.artist,
            duration_s=216.0,
            score=99.0,
            url="https://www.youtube.com/watch?v=abc123def45",
        )
        return ProviderResult(
            source=self.name,
            path=self.path if self.reason is MatchReason.MATCHED else None,
            reason=self.reason,
            query=f"{track.artist} - {track.title}",
            candidates=(candidate,),
            selected=candidate if self.reason is MatchReason.MATCHED else None,
            review=candidate if self.review else None,
            review_id=self.review_id,
            skip_duration_check=self.skip_duration_check,
            duration_diff_s=0.0,
            actual_codec="opus" if self.reason is MatchReason.MATCHED else None,
            actual_bitrate=160_000 if self.reason is MatchReason.MATCHED else None,
            actual_duration_s=216.0 if self.reason is MatchReason.MATCHED else None,
            actual_sample_rate=48_000 if self.reason is MatchReason.MATCHED else None,
            search_ms=120,
            download_ms=500,
            probe_ms=20,
            fingerprint="ytmatch-v1|test",
        )


async def test_acquirer_accepts_reported_candidate_without_tags(
    db, track, tmp_path, monkeypatch
):
    await db.upsert_track(track)
    candidate = tmp_path / "download.webm"
    candidate.write_bytes(b"audio")

    async def probe(path):
        return AudioProbe(
            codec="opus",
            bitrate=160_000,
            duration_s=216.0,
            sample_rate=48_000,
            size=2048,
        )

    monkeypatch.setattr("spotify_bot.audio.service.probe_audio", probe)
    acquirer = AudioAcquirer(
        db,
        [ReportedProvider(candidate)],
        tmp_path,
        ytdlp_duration_tolerance_s=5.0,
    )

    result = await acquirer.acquire(track)

    assert result is not None
    assert result.path == candidate
    assert result.file.codec == "opus"
    assert result.file.bitrate == 160_000
    assert result.file.sample_rate == 48_000
    assert result.file.source == "ytdlp"
    report = await db.get_match_report(track.spotify_id)
    assert report is not None
    assert report.status == "matched"
    assert report.source == "ytdlp"
    assert report.actual_sample_rate == 48_000
    assert report.candidates[0].video_id == "abc123def45"


async def test_acquirer_persists_borderline_candidate_for_review(db, track, tmp_path):
    await db.upsert_track(track)
    candidate = tmp_path / "download.webm"
    candidate.write_bytes(b"audio")
    acquirer = AudioAcquirer(
        db,
        [
            ReportedProvider(
                candidate,
                reason=MatchReason.BELOW_THRESHOLD,
                review=True,
            )
        ],
        tmp_path,
    )

    assert await acquirer.acquire(track) is None

    review = await db.get_pending_review(track.spotify_id)
    assert review is not None
    assert review.video_id == "abc123def45"
    assert review.url == "https://www.youtube.com/watch?v=abc123def45"
    assert review.reason_code == "below_threshold"


async def test_acquirer_rejects_reported_candidate_outside_ytdlp_tolerance(
    db, track, tmp_path, monkeypatch
):
    candidate = tmp_path / "download.webm"
    candidate.write_bytes(b"audio")

    async def probe(path):
        return AudioProbe(
            codec="opus",
            bitrate=160_000,
            duration_s=223.0,
            sample_rate=48_000,
            size=2048,
        )

    monkeypatch.setattr("spotify_bot.audio.service.probe_audio", probe)
    acquirer = AudioAcquirer(
        db,
        [ReportedProvider(candidate)],
        tmp_path,
        ytdlp_duration_tolerance_s=5.0,
    )

    assert await acquirer.acquire(track) is None
    assert not candidate.exists()
    report = await db.get_match_report(track.spotify_id)
    assert report is not None
    assert report.status == "missing"
    assert report.reason_code is MatchReason.DURATION_MISMATCH
    assert report.duration_diff_s is None


async def test_acquirer_accepts_approved_review_outside_tolerance(
    db, track, tmp_path, monkeypatch
):
    await db.upsert_track(track)
    candidate = tmp_path / "approved.webm"
    candidate.write_bytes(b"audio")
    review = await db.upsert_match_review(
        MatchReview(
            spotify_id=track.spotify_id,
            video_id="approved001",
            url="https://www.youtube.com/watch?v=approved001",
            title=track.title,
            channel=track.artist,
            duration_s=230.0,
            score=66.0,
            reason_code="below_threshold",
        )
    )
    assert review.id is not None
    await db.approve_match_review(review.id)

    async def probe(path):
        return AudioProbe(
            codec="opus",
            bitrate=160_000,
            duration_s=230.0,
            sample_rate=48_000,
            size=2048,
        )

    monkeypatch.setattr("spotify_bot.audio.service.probe_audio", probe)
    acquirer = AudioAcquirer(
        db,
        [
            ReportedProvider(
                candidate,
                review_id=review.id,
                skip_duration_check=True,
            )
        ],
        tmp_path,
        ytdlp_duration_tolerance_s=5.0,
    )

    result = await acquirer.acquire(track)

    assert result is not None
    assert result.path == candidate
    assert await db.get_approved_review(track.spotify_id) is None


async def test_acquirer_keeps_approved_review_when_candidate_is_missing(
    db, track, tmp_path
):
    await db.upsert_track(track)
    review = await db.upsert_match_review(
        MatchReview(
            spotify_id=track.spotify_id,
            video_id="missing001",
            url="https://www.youtube.com/watch?v=missing001",
            title=track.title,
            channel=track.artist,
            duration_s=230.0,
            score=66.0,
            reason_code="below_threshold",
        )
    )
    assert review.id is not None
    await db.approve_match_review(review.id)
    acquirer = AudioAcquirer(
        db,
        [
            ReportedProvider(
                tmp_path / "missing.webm",
                review_id=review.id,
                skip_duration_check=True,
            )
        ],
        tmp_path,
        ytdlp_duration_tolerance_s=5.0,
    )

    assert await acquirer.acquire(track) is None

    assert await db.get_approved_review(track.spotify_id) is not None


def _probe() -> AudioProbe:
    return AudioProbe(
        codec="opus",
        bitrate=160_000,
        duration_s=216.0,
        sample_rate=48_000,
        size=2048,
    )
