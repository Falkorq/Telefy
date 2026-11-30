"""Provider-level search, enrichment, cache and error mapping tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spotify_bot.audio.probe import AudioProbe
from spotify_bot.audio.providers.ytdlp import (
    YtDlpProvider,
    classify_ytdlp_error,
)
from spotify_bot.models import MatchReason, MatchReport, MatchReview, utcnow_iso


def _entry(
    video_id: str,
    *,
    title: str,
    channel: str,
    duration: float | None,
) -> dict[str, object]:
    return {
        "id": video_id,
        "title": title,
        "channel": channel,
        "duration": duration,
        "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
    }


def _search_json(entries: list[dict[str, object]]) -> str:
    return json.dumps({"entries": entries})


async def test_full_info_is_requested_only_for_top_three_missing_durations(
    db, track, tmp_path, monkeypatch
):
    provider = YtDlpProvider(tmp_path, db=db, retry_backoff_s=0)
    search_calls = 0
    info_calls: list[str] = []
    entries = [
        _entry(
            f"vid{index:08d}",
            title=track.title,
            channel=track.artist,
            duration=None,
        )
        for index in range(5)
    ]

    async def fake_run(args, timeout_s):
        nonlocal search_calls
        if args[-1].startswith("ytsearch"):
            search_calls += 1
            return 0, _search_json(entries), ""
        if "--dump-single-json" in args:
            info_calls.append(args[-1])
            return 0, json.dumps({"duration": 216, "channel": track.artist}), ""
        template = Path(args[args.index("--output") + 1])
        path = Path(str(template).replace("%(id)s", "vid00000000").replace("%(ext)s", "m4a"))
        path.write_bytes(b"audio")
        return 0, f"{path}\n", ""

    async def fake_probe(path):
        return AudioProbe(
            codec="aac",
            bitrate=256_000,
            duration_s=216.0,
            sample_rate=44_100,
            size=2048,
        )

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)
    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.probe_audio", fake_probe)

    result = await provider.acquire_result(track)

    assert result.path is not None
    assert search_calls == 1
    assert len(info_calls) == 3
    assert all("watch?v=vid" in url for url in info_calls)
    assert result.actual_codec == "aac"
    assert result.actual_bitrate == 256_000


async def test_search_cache_avoids_second_search(db, track, tmp_path, monkeypatch):
    provider = YtDlpProvider(tmp_path, db=db, retry_backoff_s=0)
    calls = 0

    async def fake_run(args, timeout_s):
        nonlocal calls
        calls += 1
        return 0, _search_json(
            [
                _entry(
                    "bad00000001",
                    title="Completely Different Song",
                    channel="Another Artist",
                    duration=216,
                )
            ]
        ), ""

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)

    first = await provider.acquire_result(track)
    second = await provider.acquire_result(track)

    assert first.path is None
    assert second.path is None
    assert second.reason is MatchReason.BELOW_THRESHOLD
    assert calls == 3
    assert second.cache_hit is True


async def test_fresh_negative_report_skips_ytdlp(db, track, tmp_path, monkeypatch):
    provider = YtDlpProvider(tmp_path, db=db, retry_backoff_s=0)
    now = utcnow_iso()
    await db.upsert_match_report(
        MatchReport(
            spotify_id=track.spotify_id,
            status="missing",
            reason_code=MatchReason.DURATION_MISMATCH,
            query="Tame Impala - The Less I Know the Better",
            fingerprint=provider.fingerprint,
            created_at=now,
            updated_at=now,
        )
    )
    calls = 0

    async def fake_run(args, timeout_s):
        nonlocal calls
        calls += 1
        return 1, "", "should not run"

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)

    result = await provider.acquire_result(track)

    assert result.cache_hit is True
    assert result.reason is MatchReason.DURATION_MISMATCH
    assert calls == 0


async def test_stale_negative_report_is_ignored(db, track, tmp_path, monkeypatch):
    provider = YtDlpProvider(
        tmp_path,
        db=db,
        negative_cache_ttl_h=1,
        retry_backoff_s=0,
    )
    old = datetime(2020, 1, 1, tzinfo=UTC).isoformat(timespec="seconds")
    await db.upsert_match_report(
        MatchReport(
            spotify_id=track.spotify_id,
            status="missing",
            reason_code=MatchReason.BELOW_THRESHOLD,
            fingerprint=provider.fingerprint,
            created_at=old,
            updated_at=old,
        )
    )
    calls = 0

    async def fake_run(args, timeout_s):
        nonlocal calls
        calls += 1
        return 0, _search_json([]), ""

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)

    result = await provider.acquire_result(track)

    assert calls == 3
    assert result.reason is MatchReason.NO_CANDIDATES


async def test_bot_check_on_one_video_does_not_abort_other_candidates(
    db, track, tmp_path, monkeypatch
):
    provider = YtDlpProvider(tmp_path, db=db, retry_backoff_s=0)
    entries = [
        _entry("aaa00000001", title=track.title, channel=track.artist, duration=216),
        _entry("bbb00000002", title=track.title, channel=track.artist, duration=216),
    ]

    async def fake_run(args, timeout_s):
        if args[-1].startswith("ytsearch"):
            return 0, _search_json(entries), ""
        if args[-1].endswith("aaa00000001"):
            return 1, "", "ERROR: Sign in to confirm you're not a bot"
        template = Path(args[args.index("--output") + 1])
        path = Path(str(template).replace("%(id)s", "bbb00000002").replace("%(ext)s", "m4a"))
        path.write_bytes(b"audio")
        return 0, f"{path}\n", ""

    async def fake_probe(path):
        return AudioProbe(
            codec="aac",
            bitrate=256_000,
            duration_s=216.0,
            sample_rate=44_100,
            size=2048,
        )

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)
    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.probe_audio", fake_probe)

    result = await provider.acquire_result(track)

    assert result.path is not None
    assert result.selected is not None
    assert result.selected.video_id == "bbb00000002"
    assert any(
        item.video_id == "aaa00000001" and item.rejected == "bot_check"
        for item in result.candidates
    )


def test_search_args_use_the_explicit_query(tmp_path, track):
    provider = YtDlpProvider(tmp_path)

    args = provider.build_search_args(track, "custom artist - custom title")

    assert args[-1] == "ytsearch5:custom artist - custom title"


def test_proxy_is_passed_to_search_info_and_download(tmp_path, track):
    from spotify_bot.audio.youtube_match import YouTubeCandidate

    provider = YtDlpProvider(tmp_path, proxy="http://127.0.0.1:1080")
    candidate = YouTubeCandidate(
        video_id="abc123def45",
        title=track.title,
        channel=track.artist,
        duration_s=216.0,
        url="https://www.youtube.com/watch?v=abc123def45",
    )

    for args in (
        provider.build_search_args(track),
        provider.build_info_args(candidate),
        provider.build_download_args(candidate, tmp_path),
    ):
        assert args[args.index("--proxy") + 1] == "http://127.0.0.1:1080"


async def test_cookie_source_is_not_rewritten_by_ytdlp(tmp_path, monkeypatch):
    source = tmp_path / "cookies.txt"
    content = (
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t9999999999\tLOGIN_INFO\tsecret\n"
        ".youtube.com\tTRUE\t/\tTRUE\t9999999999\tSAPISID\tsecret\n"
    )
    source.write_text(content, encoding="utf-8")
    provider = YtDlpProvider(tmp_path, cookies_file=source, retry_backoff_s=0)
    captured: dict[str, str] = {}

    async def fake_run(args, timeout_s):
        captured["cookie_path"] = args[args.index("--cookies") + 1]
        return 0, "", ""

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)

    await provider._run_with_retry(
        ["yt-dlp", "--cookies", str(source), "ytsearch1:test"], 5
    )

    assert captured["cookie_path"] != str(source)
    assert not Path(captured["cookie_path"]).exists()
    assert source.read_text(encoding="utf-8") == content


async def test_approved_review_forces_candidate_download(
    db, track, tmp_path, monkeypatch
):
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
    provider = YtDlpProvider(tmp_path, db=db, retry_backoff_s=0)

    async def fake_run(args, timeout_s):
        template = Path(args[args.index("--output") + 1])
        path = Path(str(template).replace("%(id)s", "approved001").replace("%(ext)s", "m4a"))
        path.write_bytes(b"audio")
        return 0, f"{path}\n", ""

    async def fake_probe(path):
        return AudioProbe(
            codec="aac",
            bitrate=256_000,
            duration_s=230.0,
            sample_rate=44_100,
            size=2048,
        )

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)
    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.probe_audio", fake_probe)

    result = await provider.acquire_result(track)

    assert result.path is not None
    assert result.selected is not None
    assert result.selected.video_id == "approved001"
    # The provider only downloads; AudioAcquirer consumes the review after
    # the file passes its (relaxed) verification.
    assert await db.get_approved_review(track.spotify_id) is not None


async def test_bot_check_cooldown_stops_network_storm(db, track, tmp_path, monkeypatch):
    provider = YtDlpProvider(
        tmp_path,
        db=db,
        bot_check_cooldown_min=60,
        retry_backoff_s=0,
    )
    calls = 0

    async def fake_run(args, timeout_s):
        nonlocal calls
        calls += 1
        return 1, "", "ERROR: Sign in to confirm you're not a bot"

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)

    first = await provider.acquire_result(track)
    second = await provider.acquire_result(track)

    assert first.reason is MatchReason.BOT_CHECK
    assert second.reason is MatchReason.BOT_CHECK
    assert second.cache_hit is True
    assert calls == 1


async def test_stale_cooldown_from_other_cookies_is_ignored(
    db, track, tmp_path, monkeypatch
):
    provider = YtDlpProvider(tmp_path, db=db, retry_backoff_s=0)
    await db.set_state(
        "ytdlp:bot_check",
        json.dumps({"until": 9999999999, "fingerprint": "old-fingerprint"}),
    )
    calls = 0

    async def fake_run(args, timeout_s):
        nonlocal calls
        calls += 1
        return 0, _search_json([]), ""

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)

    result = await provider.acquire_result(track)

    assert calls == 3
    assert result.reason is MatchReason.NO_CANDIDATES


async def test_download_falls_back_to_next_candidate(db, track, tmp_path, monkeypatch):
    provider = YtDlpProvider(tmp_path, db=db, retry_backoff_s=0)
    entries = [
        _entry("aaa00000001", title=track.title, channel=track.artist, duration=216),
        _entry("bbb00000002", title=track.title, channel=track.artist, duration=216),
    ]

    async def fake_run(args, timeout_s):
        if args[-1].startswith("ytsearch"):
            return 0, _search_json(entries), ""
        if args[-1].endswith("aaa00000001"):
            return 1, "", "ERROR: HTTP Error 403: Forbidden"
        template = Path(args[args.index("--output") + 1])
        path = Path(str(template).replace("%(id)s", "bbb00000002").replace("%(ext)s", "m4a"))
        path.write_bytes(b"audio")
        return 0, f"{path}\n", ""

    async def fake_probe(path):
        return AudioProbe(
            codec="aac",
            bitrate=256_000,
            duration_s=216.0,
            sample_rate=44_100,
            size=2048,
        )

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)
    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.probe_audio", fake_probe)

    result = await provider.acquire_result(track)

    assert result.path is not None
    assert result.selected is not None
    assert result.selected.video_id == "bbb00000002"
    assert result.candidates[0].rejected == "download_failed" or any(
        item.rejected == "download_failed" for item in result.candidates
    )


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (
            "ERROR: Sign in to confirm you're not a bot. Use --cookies",
            MatchReason.BOT_CHECK,
        ),
        ("ERROR: This video is not available in your country", MatchReason.GEO_BLOCKED),
        ("ERROR: This video is age-restricted", MatchReason.AGE_RESTRICTED),
        ("ERROR: HTTP Error 429: Too Many Requests", MatchReason.DOWNLOAD_FAILED),
    ],
)
def test_error_mapping(stderr, expected):
    reason, _ = classify_ytdlp_error(stderr, 1)
    assert reason is expected


def test_http_status_is_preserved():
    reason, status = classify_ytdlp_error("ERROR: HTTP Error 429: Too Many Requests", 1)
    assert reason is MatchReason.DOWNLOAD_FAILED
    assert status == 429


def test_candidate_report_contains_top_three_only(db, track, tmp_path):
    provider = YtDlpProvider(tmp_path, db=db)
    assert provider.search_results == 5
    assert provider.full_info_top_n == 3
    assert provider.duration_tolerance_s == 5
    assert provider.fingerprint.startswith("ytmatch-v1|")
