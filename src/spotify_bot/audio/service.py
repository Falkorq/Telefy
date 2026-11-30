"""Audio acquisition: indexed files first, then the provider chain."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ..db import Database
from ..models import (
    AudioFile,
    CandidateReport,
    MatchReason,
    MatchReport,
    MatchReview,
    Track,
    utcnow_iso,
)
from ..spotify.matcher import (
    MAX_DURATION_DIFF_S,
    MatchStep,
    best_match,
    duration_diff_s,
    match_file,
)
from .analyze import analyze_file
from .probe import probe_audio
from .providers.base import AudioProvider, ProviderResult, ReportingAudioProvider

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AcquiredAudio:
    """A verified audio file plus its indexed metadata row."""

    path: Path
    file: AudioFile


@dataclass(frozen=True)
class AcquisitionOutcome:
    """Acquisition result plus the report persisted by the caller."""

    audio: AcquiredAudio | None
    report: MatchReport


class AudioAcquirer:
    """Resolve a track to a verified file and index it in ``files``.

    Indexed local files and streamrip/local candidates keep the strict matcher
    and the three-second window. yt-dlp candidates were already scored before
    download; after download they are verified by ffprobe and the opt-in
    yt-dlp duration tolerance, not by re-fuzzy-matching missing tags.
    """

    def __init__(
        self,
        db: Database,
        providers: Sequence[AudioProvider],
        inbox_dir: Path,
        *,
        ytdlp_duration_tolerance_s: float = 5.0,
    ) -> None:
        self.db = db
        self.providers = list(providers)
        self.inbox_dir = Path(inbox_dir)
        self.ytdlp_duration_tolerance_s = max(
            MAX_DURATION_DIFF_S, min(8.0, ytdlp_duration_tolerance_s)
        )

    async def acquire(self, track: Track) -> AcquiredAudio | None:
        outcome = await self.acquire_with_report(track)
        await self._save_report(outcome.report)
        return outcome.audio

    async def acquire_with_report(self, track: Track) -> AcquisitionOutcome:
        attempted: list[str] = []
        results: list[ProviderResult] = []
        candidates: list[CandidateReport] = []

        files = [file for file in await self.db.get_files() if file.deleted_at is None]
        match = best_match(track, files)
        if match is not None and match.file.path.exists():
            attempted.append("local")
            return AcquisitionOutcome(
                audio=AcquiredAudio(path=match.file.path, file=match.file),
                report=_matched_report(
                    track,
                    match.file,
                    source=match.file.source or "local",
                    attempted=attempted,
                ),
            )

        for provider in self.providers:
            if provider.name not in attempted:
                attempted.append(provider.name)
            try:
                if isinstance(provider, ReportingAudioProvider):
                    result = await provider.acquire_result(track)
                    results.append(result)
                    candidates.extend(result.candidates)
                    if result.path is None:
                        continue
                    audio, rejection = await self._accept_reported(
                        track, provider.name, result
                    )
                    if audio is not None:
                        if result.review_id is not None:
                            try:
                                await self.db.mark_review_used(result.review_id)
                            except Exception:
                                logger.warning(
                                    "could not mark review %s used",
                                    result.review_id,
                                    exc_info=True,
                                )
                        return AcquisitionOutcome(
                            audio=audio,
                            report=_report_from_result(
                                track,
                                audio.file,
                                result,
                                attempted=attempted,
                                candidates=_merge_candidates(
                                    candidates, result.candidates
                                ),
                            ),
                        )
                    if rejection is not None and results:
                        results[-1] = replace(
                            result, path=None, reason=rejection
                        )
                    continue

                candidate = await provider.acquire(track)
            except Exception:
                logger.warning(
                    "audio provider %s failed for %s",
                    provider.name,
                    track.spotify_id,
                    exc_info=True,
                )
                results.append(
                    ProviderResult(
                        source=provider.name,
                        reason=MatchReason.DOWNLOAD_FAILED,
                    )
                )
                continue
            if candidate is None:
                results.append(
                    ProviderResult(
                        source=provider.name,
                        reason=MatchReason.NO_CANDIDATES,
                    )
                )
                continue

            candidate = Path(candidate)
            if not candidate.exists():
                logger.warning(
                    "audio provider %s returned a missing file: %s",
                    provider.name,
                    candidate,
                )
                results.append(
                    ProviderResult(
                        source=provider.name,
                        reason=MatchReason.DOWNLOAD_FAILED,
                    )
                )
                continue

            audio = await self._accept_strict(track, provider.name, candidate)
            if audio is not None:
                return AcquisitionOutcome(
                    audio=audio,
                    report=_matched_report(
                        track,
                        audio.file,
                        source=provider.name,
                        attempted=attempted,
                        candidates=_merge_candidates(candidates, ()),
                    ),
                )

        report = _missing_report(
            track,
            attempted=attempted,
            results=results,
            candidates=_merge_candidates(candidates, ()),
        )
        review = next((item.review for item in results if item.review), None)
        if review is not None and track.spotify_id:
            await self.db.upsert_match_review(
                MatchReview(
                    spotify_id=track.spotify_id,
                    video_id=review.video_id,
                    url=review.url or f"https://www.youtube.com/watch?v={review.video_id}",
                    title=review.title,
                    channel=review.channel,
                    duration_s=review.duration_s,
                    score=review.score,
                    reason_code=report.reason_code.value,
                )
            )
        return AcquisitionOutcome(audio=None, report=report)

    async def _accept_reported(
        self, track: Track, provider_name: str, result: ProviderResult
    ) -> tuple[AcquiredAudio | None, MatchReason | None]:
        path = Path(result.path) if result.path is not None else None
        if path is None or not path.exists():
            return None, MatchReason.DOWNLOAD_FAILED

        probe = await probe_audio(path)
        if probe is None or probe.duration_s is None:
            try:
                file = analyze_file(path)
            except Exception:
                logger.warning(
                    "rejecting unreadable yt-dlp candidate %s", path, exc_info=True
                )
                self._discard(path)
                return None, MatchReason.DOWNLOAD_FAILED
            duration_s = file.duration_s
            codec = file.codec
            bitrate = file.bitrate
            sample_rate = file.sample_rate
            size = file.size
        else:
            duration_s = probe.duration_s
            codec = probe.codec
            bitrate = probe.bitrate
            sample_rate = probe.sample_rate
            size = probe.size

        if duration_s is None or (size or 0) <= 0:
            logger.warning("rejecting yt-dlp candidate without duration: %s", path)
            self._discard(path)
            return None, MatchReason.DOWNLOAD_FAILED

        diff = (
            abs((track.duration_ms or 0) / 1000.0 - duration_s)
            if track.duration_ms
            else None
        )
        if (
            not result.skip_duration_check
            and diff is not None
            and diff > self.ytdlp_duration_tolerance_s
        ):
            logger.warning(
                "rejecting yt-dlp candidate %s from %s: duration is %.1fs off",
                path,
                provider_name,
                diff,
            )
            self._discard(path)
            return None, MatchReason.DURATION_MISMATCH

        file = AudioFile(
            path=path,
            isrc=track.isrc,
            title=track.title,
            artist=track.artist,
            duration_s=duration_s,
            codec=codec,
            bitrate=bitrate,
            sample_rate=sample_rate,
            size=size,
            source=provider_name,
        )
        matched_file = replace(
            file,
            matched_spotify_id=track.spotify_id or None,
        )
        await self.db.upsert_file(matched_file)
        return AcquiredAudio(path=matched_file.path, file=matched_file), None

    async def _accept_strict(
        self, track: Track, provider_name: str, candidate: Path
    ) -> AcquiredAudio | None:
        try:
            file = analyze_file(candidate)
        except Exception:
            logger.warning(
                "rejecting unreadable audio candidate %s", candidate, exc_info=True
            )
            self._discard(candidate)
            return None

        match = match_file(track, file)
        if (
            match is not None
            and match.step is not MatchStep.ISRC
            and not _duration_acceptable(track, file)
        ):
            logger.warning(
                "rejecting wrong-version candidate %s from %s: duration is %s seconds off",
                candidate,
                provider_name,
                duration_diff_s(track, file),
            )
            match = None
        if match is None:
            logger.warning(
                "rejecting audio candidate %s from %s: no match",
                candidate,
                provider_name,
            )
            self._discard(candidate)
            return None

        matched_file = replace(
            file,
            matched_spotify_id=track.spotify_id or None,
            source=provider_name,
        )
        await self.db.upsert_file(matched_file)
        return AcquiredAudio(path=matched_file.path, file=matched_file)

    async def _save_report(self, report: MatchReport) -> None:
        if not report.spotify_id:
            return
        try:
            await self.db.upsert_match_report(report)
        except Exception:
            logger.warning(
                "could not persist match report for %s",
                report.spotify_id,
                exc_info=True,
            )

    def _discard(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("could not delete rejected audio candidate %s", path)


def _duration_acceptable(track: Track, file: AudioFile) -> bool:
    """Non-ISRC candidates must respect the 3s window when duration is known."""
    diff = duration_diff_s(track, file)
    return diff is None or diff <= MAX_DURATION_DIFF_S


def _matched_report(
    track: Track,
    file: AudioFile,
    *,
    source: str,
    attempted: list[str],
    candidates: tuple[CandidateReport, ...] = (),
) -> MatchReport:
    now = utcnow_iso()
    return MatchReport(
        spotify_id=track.spotify_id,
        status="matched",
        reason_code=MatchReason.MATCHED,
        attempted_sources=tuple(attempted),
        candidates=candidates,
        source=source,
        duration_diff_s=duration_diff_s(track, file),
        actual_codec=file.codec,
        actual_bitrate=file.bitrate,
        actual_duration_s=file.duration_s,
        actual_sample_rate=file.sample_rate,
        created_at=now,
        updated_at=now,
    )


def _report_from_result(
    track: Track,
    file: AudioFile,
    result: ProviderResult,
    *,
    attempted: list[str],
    candidates: tuple[CandidateReport, ...],
) -> MatchReport:
    now = utcnow_iso()
    return MatchReport(
        spotify_id=track.spotify_id,
        status="matched",
        reason_code=MatchReason.MATCHED,
        query=result.query,
        attempted_sources=tuple(attempted),
        candidates=candidates,
        source=result.source,
        duration_diff_s=result.duration_diff_s
        if result.duration_diff_s is not None
        else duration_diff_s(track, file),
        actual_codec=result.actual_codec or file.codec,
        actual_bitrate=result.actual_bitrate or file.bitrate,
        actual_duration_s=result.actual_duration_s or file.duration_s,
        actual_sample_rate=result.actual_sample_rate or file.sample_rate,
        search_ms=result.search_ms,
        download_ms=result.download_ms,
        probe_ms=result.probe_ms,
        http_status=result.http_status,
        fingerprint=result.fingerprint,
        created_at=now,
        updated_at=now,
    )


def _missing_report(
    track: Track,
    *,
    attempted: list[str],
    results: list[ProviderResult],
    candidates: tuple[CandidateReport, ...],
) -> MatchReport:
    now = utcnow_iso()
    reason = _missing_reason(results)
    query = next((item.query for item in results if item.query), None)
    fingerprint = next(
        (item.fingerprint for item in results if item.fingerprint), None
    )
    http_status = next(
        (item.http_status for item in results if item.http_status is not None), None
    )
    return MatchReport(
        spotify_id=track.spotify_id,
        status="missing",
        reason_code=reason,
        query=query,
        attempted_sources=tuple(attempted),
        candidates=candidates,
        search_ms=_sum_optional(item.search_ms for item in results),
        download_ms=_sum_optional(item.download_ms for item in results),
        probe_ms=_sum_optional(item.probe_ms for item in results),
        http_status=http_status,
        fingerprint=fingerprint,
        created_at=now,
        updated_at=now,
    )


def _missing_reason(results: list[ProviderResult]) -> MatchReason:
    reasons = [item.reason for item in results]
    for severe in (
        MatchReason.BOT_CHECK,
        MatchReason.GEO_BLOCKED,
        MatchReason.AGE_RESTRICTED,
        MatchReason.DURATION_MISMATCH,
        MatchReason.BELOW_THRESHOLD,
        MatchReason.DOWNLOAD_FAILED,
    ):
        if severe in reasons:
            return severe
    return MatchReason.NO_CANDIDATES


def _merge_candidates(
    first: Sequence[CandidateReport],
    second: Sequence[CandidateReport],
) -> tuple[CandidateReport, ...]:
    merged: dict[str, CandidateReport] = {}
    for item in (*first, *second):
        current = merged.get(item.video_id)
        if current is None or (item.score or 0) > (current.score or 0):
            merged[item.video_id] = item
    return tuple(
        sorted(
            merged.values(),
            key=lambda item: (-(item.score or 0), item.video_id),
        )[:3]
    )


def _sum_optional(values: Iterable[int | None]) -> int | None:
    present = [value for value in values if value is not None]
    return sum(present) if present else None
