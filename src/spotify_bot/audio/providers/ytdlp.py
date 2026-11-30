"""yt-dlp / YouTube provider with candidate scoring before download."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from ...db import Database
from ...models import CandidateReport, MatchReason, Track
from ..probe import AudioProbe, probe_audio
from ..transcode import run_command
from ..youtube_match import (
    SCORING_VERSION,
    CandidateSelection,
    ScoredCandidate,
    YouTubeCandidate,
    candidate_queries,
    candidate_query,
    select_candidate,
    with_details,
)
from .base import ProviderResult, newest_audio_file

logger = logging.getLogger(__name__)

MAX_FULL_INFO_PER_SEARCH: Final = 3
MAX_DOWNLOAD_ATTEMPTS: Final = 3
MIN_AUDIO_BYTES: Final = 1024
BOT_CHECK_STATE_KEY: Final = "ytdlp:bot_check"
_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")


@dataclass(frozen=True, kw_only=True)
class _SearchOutcome:
    candidates: list[YouTubeCandidate]
    elapsed_ms: int
    reason: MatchReason | None = None
    http_status: int | None = None
    cache_hit: bool = False


@dataclass(frozen=True, kw_only=True)
class _DownloadOutcome:
    path: Path | None
    reason: MatchReason | None = None
    http_status: int | None = None
    elapsed_ms: int = 0
    probe_ms: int = 0
    probe: AudioProbe | None = None


class YtDlpProvider:
    """Search YouTube, score candidates, then download only a verified one."""

    name = "ytdlp"

    def __init__(
        self,
        tmp_dir: Path,
        cookies_file: Path | None = None,
        timeout_s: int = 180,
        *,
        db: Database | None = None,
        search_results: int = 5,
        full_info_top_n: int = 3,
        min_score: float = 80.0,
        duration_tolerance_s: float = 5.0,
        search_cache_ttl_h: float = 24.0,
        negative_cache_ttl_h: float = 6.0,
        bot_check_cooldown_min: int = 60,
        proxy: str | None = None,
        retry_backoff_s: float = 1.0,
    ) -> None:
        self.tmp_dir = Path(tmp_dir)
        self.cookies_file = Path(cookies_file) if cookies_file is not None else None
        self.timeout_s = timeout_s
        self.db = db
        self.search_results = max(1, min(20, search_results))
        self.full_info_top_n = max(0, min(MAX_FULL_INFO_PER_SEARCH, full_info_top_n))
        self.min_score = max(0.0, min(100.0, min_score))
        self.duration_tolerance_s = max(3.0, min(8.0, duration_tolerance_s))
        self.search_cache_ttl_h = max(0.0, search_cache_ttl_h)
        self.negative_cache_ttl_h = max(0.0, negative_cache_ttl_h)
        self.bot_check_cooldown_min = max(0, bot_check_cooldown_min)
        self.proxy = proxy.strip() if proxy and proxy.strip() else None
        self.retry_backoff_s = max(0.0, retry_backoff_s)
        proxy_sig = (
            hashlib.sha256(self.proxy.encode()).hexdigest()[:12]
            if self.proxy
            else "none"
        )
        self.fingerprint = (
            f"{SCORING_VERSION}|n={self.search_results}|"
            f"full={self.full_info_top_n}|min={self.min_score:g}|"
            f"tol={self.duration_tolerance_s:g}|cookies={_cookie_signature(self.cookies_file)}|"
            f"proxy={proxy_sig}"
        )
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    # -- public API -----------------------------------------------------

    async def acquire(self, track: Track) -> Path | None:
        result = await self.acquire_result(track)
        return result.path

    async def acquire_result(self, track: Track) -> ProviderResult:
        started = time.monotonic()
        forced = await self._approved_review(track)
        if forced is not None:
            return forced
        query = candidate_query(track)
        if await self._cooldown_active():
            return ProviderResult(
                source=self.name,
                reason=MatchReason.BOT_CHECK,
                query=query,
                fingerprint=self.fingerprint,
                cache_hit=True,
            )
        cached = await self._cached_negative(track)
        if cached is not None:
            return cached

        search = await self._search(track, query)
        if search.reason is not None and not search.candidates:
            if search.reason is MatchReason.BOT_CHECK:
                await self._set_cooldown()
            return ProviderResult(
                source=self.name,
                reason=search.reason,
                query=query,
                search_ms=search.elapsed_ms,
                http_status=search.http_status,
                fingerprint=self.fingerprint,
                cache_hit=search.cache_hit,
            )

        candidates = list(search.candidates)
        selection = select_candidate(
            track,
            candidates,
            duration_tolerance_s=self.duration_tolerance_s,
            min_score=self.min_score,
        )
        total_search_ms = search.elapsed_ms
        last_reason = search.reason
        last_http = search.http_status
        cache_hit = search.cache_hit
        for alternate in candidate_queries(track)[1:]:
            if selection.best is not None:
                break
            alternate_search = await self._search(track, alternate)
            total_search_ms += alternate_search.elapsed_ms
            cache_hit = cache_hit or alternate_search.cache_hit
            if alternate_search.candidates:
                candidates = _merge_youtube_candidates(
                    candidates, alternate_search.candidates
                )
            if alternate_search.reason is not None:
                last_reason = alternate_search.reason
                last_http = alternate_search.http_status
            selection = select_candidate(
                track,
                candidates,
                duration_tolerance_s=self.duration_tolerance_s,
                min_score=self.min_score,
            )
        search = _SearchOutcome(
            candidates=candidates,
            elapsed_ms=total_search_ms,
            reason=last_reason,
            http_status=last_http,
            cache_hit=cache_hit,
        )
        candidates, enrichment_ms = await self._enrich_missing_durations(
            track, selection
        )
        if enrichment_ms:
            selection = select_candidate(
                track,
                candidates,
                duration_tolerance_s=self.duration_tolerance_s,
                min_score=self.min_score,
            )
        search_ms = search.elapsed_ms + enrichment_ms

        if selection.best is None or selection.reason is not None:
            return ProviderResult(
                source=self.name,
                reason=selection.reason or MatchReason.BELOW_THRESHOLD,
                query=query,
                candidates=tuple(item.to_report() for item in selection.top),
                review=selection.review.to_report() if selection.review else None,
                search_ms=search_ms,
                http_status=search.http_status,
                fingerprint=self.fingerprint,
                cache_hit=search.cache_hit,
            )

        result = await self._download_ranked(
            track,
            query,
            selection,
            search_ms=search_ms,
            started=started,
            cache_hit=search.cache_hit,
        )
        if result.reason is MatchReason.BOT_CHECK:
            await self._set_cooldown()
        elif result.matched:
            await self._clear_cooldown()
        return result

    # -- commands -------------------------------------------------------

    def build_search_args(self, track: Track, query: str | None = None) -> list[str]:
        """Build the flat ytsearch command (no download)."""
        search_query = query.strip() if query is not None else candidate_query(track)
        args = [
            "yt-dlp",
            "--flat-playlist",
            "--dump-single-json",
            "--no-progress",
            "--no-warnings",
            "--socket-timeout",
            "20",
        ]
        if self.cookies_file is not None:
            args.extend(["--cookies", str(self.cookies_file)])
        if self.proxy:
            args.extend(["--proxy", self.proxy])
        args.append(f"ytsearch{self.search_results}:{search_query}")
        return args

    def build_info_args(self, candidate: YouTubeCandidate) -> list[str]:
        """Build the ``download=False`` full-info command for one candidate."""
        args = [
            "yt-dlp",
            "--dump-single-json",
            "--no-playlist",
            "--no-progress",
            "--no-warnings",
            "--socket-timeout",
            "20",
        ]
        if self.cookies_file is not None:
            args.extend(["--cookies", str(self.cookies_file)])
        if self.proxy:
            args.extend(["--proxy", self.proxy])
        args.append(candidate.url or _watch_url(candidate.video_id))
        return args

    def build_download_args(
        self, candidate: YouTubeCandidate, output_dir: Path | None = None
    ) -> list[str]:
        """Build the native ``bestaudio`` download command."""
        directory = Path(output_dir) if output_dir is not None else self.tmp_dir
        args = [
            "yt-dlp",
            "--no-playlist",
            "--no-progress",
            "-f",
            "bestaudio/best",
            "--output",
            f"{directory}/%(id)s.%(ext)s",
            "--print",
            "after_move:filepath",
            "--socket-timeout",
            "30",
            "--retries",
            "3",
            "--fragment-retries",
            "3",
        ]
        if self.cookies_file is not None:
            args.extend(["--cookies", str(self.cookies_file)])
        if self.proxy:
            args.extend(["--proxy", self.proxy])
        args.append(candidate.url or _watch_url(candidate.video_id))
        return args

    def build_args(self, track: Track, output_dir: Path | None = None) -> list[str]:
        """Compatibility alias: the command no longer downloads directly."""
        del output_dir
        return self.build_search_args(track)

    # -- search and enrichment -----------------------------------------

    async def _search(self, track: Track, query: str) -> _SearchOutcome:
        cache_key = self._cache_key(query)
        if self.db is not None:
            cached = await self.db.get_search_cache(cache_key)
            if cached is not None:
                try:
                    payload = json.loads(cached)
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    cached_candidates: list[YouTubeCandidate] = []
                    for item in payload.get("candidates", []):
                        if not isinstance(item, dict):
                            continue
                        candidate = _candidate_from_dict(item)
                        if candidate is not None:
                            cached_candidates.append(candidate)
                    return _SearchOutcome(
                        candidates=cached_candidates, elapsed_ms=0, cache_hit=True
                    )

        started = time.monotonic()
        code, stdout, stderr = await self._run_with_retry(
            self.build_search_args(track, query), min(60, self.timeout_s)
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if code != 0:
            reason, http_status = classify_ytdlp_error(stderr, code)
            return _SearchOutcome(
                candidates=[],
                elapsed_ms=elapsed_ms,
                reason=reason,
                http_status=http_status,
            )

        payload = _parse_json(stdout)
        candidates = _parse_candidates(payload) if payload is not None else []
        if self.db is not None and candidates:
            await self.db.set_search_cache(
                cache_key,
                json.dumps(
                    {
                        "version": SCORING_VERSION,
                        "candidates": [_candidate_to_dict(item) for item in candidates],
                    },
                    ensure_ascii=False,
                ),
                self.search_cache_ttl_h,
            )
        return _SearchOutcome(candidates=candidates, elapsed_ms=elapsed_ms)

    async def _enrich_missing_durations(
        self, track: Track, selection: CandidateSelection
    ) -> tuple[list[YouTubeCandidate], int]:
        del track
        candidates = [item.candidate for item in selection.ranked]
        if self.full_info_top_n <= 0:
            return candidates, 0

        pending = [item for item in selection.ranked if item.candidate.duration_s is None][
            : self.full_info_top_n
        ]
        if not pending:
            return candidates, 0

        started = time.monotonic()
        by_id = {item.candidate.video_id: item.candidate for item in selection.ranked}
        for item in pending:
            details = await self._full_info(item.candidate)
            if details is None:
                continue
            by_id[item.candidate.video_id] = with_details(item.candidate, details)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return [by_id[item.video_id] for item in candidates], elapsed_ms

    async def _full_info(
        self, candidate: YouTubeCandidate
    ) -> dict[str, object] | None:
        code, stdout, stderr = await self._run_with_retry(
            self.build_info_args(candidate), min(60, self.timeout_s)
        )
        if code != 0:
            reason, _ = classify_ytdlp_error(stderr, code)
            logger.info(
                "yt-dlp full info failed for %s: %s (%s)",
                candidate.video_id,
                reason.value,
                stderr.strip()[:300],
            )
            return None
        payload = _parse_json(stdout)
        if not isinstance(payload, dict):
            return None
        return payload

    # -- download -------------------------------------------------------

    async def _download_ranked(
        self,
        track: Track,
        query: str,
        selection: CandidateSelection,
        *,
        search_ms: int,
        started: float,
        cache_hit: bool = False,
    ) -> ProviderResult:
        accepted = [item for item in selection.ranked if item.accepted][
            :MAX_DOWNLOAD_ATTEMPTS
        ]
        download_started = time.monotonic()
        failure: MatchReason | None = None
        http_status: int | None = None
        failed: dict[str, str] = {}

        for item in accepted:
            outcome = await self._download_one(track, item)
            if outcome.path is not None:
                download_ms = int((time.monotonic() - download_started) * 1000)
                probe = outcome.probe
                return ProviderResult(
                    source=self.name,
                    path=outcome.path,
                    reason=MatchReason.MATCHED,
                    query=query,
                    candidates=_reports_with_failures(selection, failed),
                    selected=item.to_report(),
                    duration_diff_s=_duration_diff(
                        track, probe.duration_s if probe is not None else None
                    ),
                    actual_codec=probe.codec if probe is not None else None,
                    actual_bitrate=probe.bitrate if probe is not None else None,
                    actual_duration_s=probe.duration_s if probe is not None else None,
                    actual_sample_rate=probe.sample_rate if probe is not None else None,
                    fingerprint=self.fingerprint,
                    search_ms=search_ms,
                    download_ms=download_ms,
                    probe_ms=outcome.probe_ms,
                    http_status=outcome.http_status,
                    cache_hit=cache_hit,
                )
            failure = _prefer_failure(failure, outcome.reason)
            http_status = outcome.http_status or http_status
            failed[item.candidate.video_id] = (
                outcome.reason or MatchReason.DOWNLOAD_FAILED
            ).value

        download_ms = int((time.monotonic() - download_started) * 1000)
        del started
        return ProviderResult(
            source=self.name,
            reason=failure or MatchReason.DOWNLOAD_FAILED,
            query=query,
            candidates=_reports_with_failures(selection, failed),
            search_ms=search_ms,
            download_ms=download_ms,
            http_status=http_status,
            fingerprint=self.fingerprint,
            cache_hit=cache_hit,
        )

    async def _download_one(
        self,
        track: Track,
        item: ScoredCandidate,
    ) -> _DownloadOutcome:
        return await self._download_candidate(
            track, item.candidate, enforce_duration=True
        )

    async def _download_candidate(
        self,
        track: Track,
        candidate: YouTubeCandidate,
        *,
        enforce_duration: bool,
    ) -> _DownloadOutcome:
        work_dir = Path(tempfile.mkdtemp(prefix="ytdlp-", dir=self.tmp_dir))
        started = time.monotonic()
        try:
            code, stdout, stderr = await self._run_with_retry(
                self.build_download_args(candidate, work_dir), self.timeout_s
            )
            if code != 0:
                reason, http_status = classify_ytdlp_error(stderr, code)
                logger.warning(
                    "yt-dlp download failed for %s: %s (%s)",
                    candidate.video_id,
                    reason.value,
                    stderr.strip()[:300],
                )
                return _DownloadOutcome(
                    path=None,
                    reason=reason,
                    http_status=http_status,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )

            lines = [line.strip() for line in stdout.splitlines() if line.strip()]
            candidate_path: Path | None = None
            if lines:
                candidate_path = Path(lines[-1])
                if not candidate_path.is_absolute():
                    candidate_path = work_dir / candidate_path
            if candidate_path is None or not candidate_path.exists():
                candidate_path = newest_audio_file(work_dir)
            if candidate_path is None:
                return _DownloadOutcome(
                    path=None,
                    reason=MatchReason.DOWNLOAD_FAILED,
                    elapsed_ms=int((time.monotonic() - started) * 1000),
                )

            probe_started = time.monotonic()
            probe = await probe_audio(candidate_path)
            probe_ms = int((time.monotonic() - probe_started) * 1000)
            if probe is None or probe.duration_s is None:
                candidate_path.unlink(missing_ok=True)
                return _DownloadOutcome(
                    path=None,
                    reason=MatchReason.DOWNLOAD_FAILED,
                    elapsed_ms=probe_ms,
                    probe_ms=probe_ms,
                )
            if (probe.size or 0) < MIN_AUDIO_BYTES:
                candidate_path.unlink(missing_ok=True)
                return _DownloadOutcome(
                    path=None,
                    reason=MatchReason.DOWNLOAD_FAILED,
                    elapsed_ms=probe_ms,
                    probe_ms=probe_ms,
                )

            actual_diff = _duration_diff(track, probe.duration_s)
            if (
                enforce_duration
                and actual_diff is not None
                and actual_diff > self.duration_tolerance_s
            ):
                candidate_path.unlink(missing_ok=True)
                return _DownloadOutcome(
                    path=None,
                    reason=MatchReason.DURATION_MISMATCH,
                    elapsed_ms=probe_ms,
                    probe_ms=probe_ms,
                )
            return _DownloadOutcome(
                path=candidate_path,
                reason=MatchReason.MATCHED,
                elapsed_ms=probe_ms,
                probe_ms=probe_ms,
                probe=probe,
            )
        finally:
            if not any(work_dir.glob("*")):
                shutil.rmtree(work_dir, ignore_errors=True)

    # -- cache ----------------------------------------------------------

    async def _approved_review(self, track: Track) -> ProviderResult | None:
        if self.db is None or not track.spotify_id:
            return None
        review = await self.db.get_approved_review(track.spotify_id)
        if review is None or review.id is None:
            return None
        candidate = YouTubeCandidate(
            video_id=review.video_id,
            title=review.title,
            channel=review.channel,
            duration_s=review.duration_s,
            url=review.url,
        )
        outcome = await self._download_candidate(
            track, candidate, enforce_duration=False
        )
        report = CandidateReport(
            video_id=review.video_id,
            title=review.title,
            channel=review.channel,
            duration_s=review.duration_s,
            score=review.score,
            url=review.url,
        )
        if outcome.path is None:
            return ProviderResult(
                source=self.name,
                reason=outcome.reason or MatchReason.DOWNLOAD_FAILED,
                query=f"review:{review.id}",
                candidates=(report,),
                fingerprint=self.fingerprint,
                download_ms=outcome.elapsed_ms,
            )
        probe = outcome.probe
        return ProviderResult(
            source=self.name,
            path=outcome.path,
            reason=MatchReason.MATCHED,
            query=f"review:{review.id}",
            candidates=(report,),
            selected=report,
            review_id=review.id,
            skip_duration_check=True,
            duration_diff_s=_duration_diff(
                track, probe.duration_s if probe is not None else None
            ),
            actual_codec=probe.codec if probe is not None else None,
            actual_bitrate=probe.bitrate if probe is not None else None,
            actual_duration_s=probe.duration_s if probe is not None else None,
            actual_sample_rate=probe.sample_rate if probe is not None else None,
            fingerprint=self.fingerprint,
            download_ms=outcome.elapsed_ms,
            probe_ms=outcome.probe_ms,
        )

    async def _cooldown_active(self) -> bool:
        """Stop hammering YouTube after a confirmed bot check.

        The state stores the cookie/proxy fingerprint. Refreshing cookies
        changes it, so a new session is retried immediately.
        """
        if self.db is None or self.bot_check_cooldown_min <= 0:
            return False
        raw = await self.db.get_state(BOT_CHECK_STATE_KEY)
        if not raw:
            return False
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return False
        if not isinstance(payload, dict):
            return False
        if payload.get("fingerprint") != self.fingerprint:
            return False
        try:
            until = float(str(payload.get("until")))
        except (TypeError, ValueError):
            return False
        return time.time() < until

    async def _set_cooldown(self) -> None:
        if self.db is None or self.bot_check_cooldown_min <= 0:
            return
        until = time.time() + self.bot_check_cooldown_min * 60
        await self.db.set_state(
            BOT_CHECK_STATE_KEY,
            json.dumps({"until": until, "fingerprint": self.fingerprint}),
        )

    async def _clear_cooldown(self) -> None:
        if self.db is None:
            return
        raw = await self.db.get_state(BOT_CHECK_STATE_KEY)
        if raw:
            await self.db.set_state(BOT_CHECK_STATE_KEY, "")

    async def _cached_negative(self, track: Track) -> ProviderResult | None:
        if self.db is None or self.negative_cache_ttl_h <= 0:
            return None
        report = await self.db.get_match_report(track.spotify_id)
        if report is None or report.status != "missing":
            return None
        if report.reason_code not in {
            MatchReason.NO_CANDIDATES,
            MatchReason.BELOW_THRESHOLD,
            MatchReason.DURATION_MISMATCH,
            MatchReason.DOWNLOAD_FAILED,
            MatchReason.BOT_CHECK,
            MatchReason.GEO_BLOCKED,
            MatchReason.AGE_RESTRICTED,
        }:
            return None
        if report.fingerprint != self.fingerprint:
            return None
        try:
            updated = datetime.fromisoformat(report.updated_at)
        except ValueError:
            return None
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        age_h = (datetime.now(UTC) - updated).total_seconds() / 3600.0
        if age_h > self.negative_cache_ttl_h:
            return None
        return ProviderResult(
            source=self.name,
            reason=report.reason_code,
            query=report.query,
            candidates=report.candidates,
            search_ms=0,
            download_ms=0,
            http_status=report.http_status,
            fingerprint=self.fingerprint,
            cache_hit=True,
        )

    def _cache_key(self, query: str) -> str:
        digest = hashlib.sha256(
            f"{self.fingerprint}|{query}".encode()
        ).hexdigest()
        return f"ytsearch:{digest}"

    async def _run_with_retry(
        self, args: list[str], timeout_s: int
    ) -> tuple[int, str, str]:
        # yt-dlp rewrites the cookie file after each request. Passing the
        # authenticated source directly lets it drop LOGIN_INFO/SAPISID on
        # some runs, so every invocation gets a disposable copy instead.
        cookie_copy: Path | None = None
        if self.cookies_file is not None and self.cookies_file.is_file():
            fd, name = tempfile.mkstemp(
                prefix="cookies-", suffix=".txt", dir=self.tmp_dir
            )
            os.close(fd)
            cookie_copy = Path(name)
            await asyncio.to_thread(shutil.copyfile, self.cookies_file, cookie_copy)
            args = [
                str(cookie_copy) if str(value) == str(self.cookies_file) else value
                for value in args
            ]
        try:
            return await self._run_with_retry_inner(args, timeout_s)
        finally:
            if cookie_copy is not None:
                cookie_copy.unlink(missing_ok=True)

    async def _run_with_retry_inner(
        self, args: list[str], timeout_s: int
    ) -> tuple[int, str, str]:
        last: tuple[int, str, str] = (1, "", "")
        for attempt in range(2):
            try:
                last = await run_command(args, timeout_s)
            except OSError as exc:
                logger.warning("yt-dlp could not start: %s", exc)
                return 127, "", str(exc)
            code, _, stderr = last
            if code == 0:
                return last
            reason, http_status = classify_ytdlp_error(stderr, code)
            if http_status == 403 or reason in {
                MatchReason.BOT_CHECK,
                MatchReason.GEO_BLOCKED,
                MatchReason.AGE_RESTRICTED,
            }:
                return last
            if attempt == 0 and self.retry_backoff_s > 0:
                await asyncio.sleep(self.retry_backoff_s)
        return last


def classify_ytdlp_error(
    stderr: str, returncode: int
) -> tuple[MatchReason, int | None]:
    """Map yt-dlp stderr to a stable reason code and optional HTTP status."""
    text = (stderr or "").casefold()
    if "confirm you're not a bot" in text or "sign in to confirm" in text:
        return MatchReason.BOT_CHECK, _http_status(text)
    if "age-restricted" in text or "confirm your age" in text:
        return MatchReason.AGE_RESTRICTED, _http_status(text)
    if (
        "not available in your country" in text
        or "geo restricted" in text
        or "blocked it in your country" in text
    ):
        return MatchReason.GEO_BLOCKED, _http_status(text)
    if returncode == 124:
        return MatchReason.DOWNLOAD_FAILED, None
    return MatchReason.DOWNLOAD_FAILED, _http_status(text)


def _http_status(text: str) -> int | None:
    match = re.search(r"http error (\d{3})", text)
    if match is None:
        match = re.search(r"\b(\d{3})\b", text)
    if match is None:
        return None
    value = int(match.group(1))
    return value if 100 <= value <= 599 else None


def _parse_json(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        return payload
    for line in reversed(text.splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _parse_candidates(payload: dict[str, Any]) -> list[YouTubeCandidate]:
    raw_entries = payload.get("entries")
    entries: list[Any]
    if isinstance(raw_entries, list):
        entries = raw_entries
    elif payload.get("id"):
        entries = [payload]
    else:
        return []
    candidates: list[YouTubeCandidate] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("_type") in {"playlist", "multi_video"}:
            continue
        candidate = _candidate_from_dict(entry)
        if candidate is not None:
            candidates.append(candidate)
    return candidates


def _candidate_from_dict(value: dict[str, Any]) -> YouTubeCandidate | None:
    video_id = value.get("id")
    if not isinstance(video_id, str) or _VIDEO_ID_RE.fullmatch(video_id) is None:
        return None
    title = value.get("title") or value.get("fulltitle") or ""
    if not isinstance(title, str) or not title.strip():
        return None
    url = value.get("webpage_url") or value.get("url")
    if not isinstance(url, str) or not url.startswith("http"):
        url = _watch_url(video_id)
    return YouTubeCandidate(
        video_id=video_id,
        title=title,
        channel=_str_or_none(value.get("channel")),
        uploader=_str_or_none(value.get("uploader")),
        duration_s=_float_or_none(value.get("duration")),
        description=_str_or_none(value.get("description")),
        live_status=_str_or_none(value.get("live_status")),
        channel_verified=bool(value.get("channel_is_verified", False)),
        url=url,
    )


def _merge_youtube_candidates(
    first: list[YouTubeCandidate], second: list[YouTubeCandidate]
) -> list[YouTubeCandidate]:
    merged: dict[str, YouTubeCandidate] = {
        item.video_id: item for item in (*first, *second)
    }
    return list(merged.values())


def _candidate_to_dict(candidate: YouTubeCandidate) -> dict[str, Any]:
    return {
        "id": candidate.video_id,
        "title": candidate.title,
        "channel": candidate.channel,
        "uploader": candidate.uploader,
        "duration": candidate.duration_s,
        "description": candidate.description,
        "live_status": candidate.live_status,
        "channel_is_verified": candidate.channel_verified,
        "webpage_url": candidate.url,
    }


def _duration_diff(track: Track, candidate_duration: float | None) -> float | None:
    if track.duration_ms is None or candidate_duration is None:
        return None
    return abs(track.duration_ms / 1000.0 - candidate_duration)


def _watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def _cookie_signature(path: Path | None) -> str:
    if path is None:
        return "none"
    try:
        stat = path.stat()
    except OSError:
        return "missing"
    return f"{stat.st_mtime_ns}:{stat.st_size}"


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _float_or_none(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


_FAILURE_PRIORITY: Final = {
    MatchReason.BOT_CHECK: 0,
    MatchReason.AGE_RESTRICTED: 1,
    MatchReason.GEO_BLOCKED: 2,
    MatchReason.DURATION_MISMATCH: 3,
    MatchReason.DOWNLOAD_FAILED: 4,
}


def _prefer_failure(
    current: MatchReason | None, new: MatchReason | None
) -> MatchReason | None:
    if new is None:
        return current
    if current is None:
        return new
    return (
        current
        if _FAILURE_PRIORITY.get(current, 99) <= _FAILURE_PRIORITY.get(new, 99)
        else new
    )


def _reports_with_failures(
    selection: CandidateSelection, failed: dict[str, str]
) -> tuple[CandidateReport, ...]:
    reports: list[CandidateReport] = []
    for item in selection.top:
        report = item.to_report()
        rejected = failed.get(report.video_id)
        reports.append(replace(report, rejected=rejected) if rejected else report)
    return tuple(reports)
