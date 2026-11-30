"""Tests for the audio provider chain: local, streamrip and yt-dlp."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

from spotify_bot.audio.probe import AudioProbe
from spotify_bot.audio.providers import (
    LocalProvider,
    StreamripProvider,
    YtDlpProvider,
    build_providers,
)
from spotify_bot.audio.youtube_match import YouTubeCandidate


async def test_local_provider_returns_matching_file(db, track, audio_file):
    await db.upsert_file(audio_file)

    provider = LocalProvider(db)

    assert provider.name == "local"
    assert await provider.acquire(track) == audio_file.path


async def test_local_provider_ignores_missing_file(db, track, audio_file):
    audio_file.path.unlink()
    await db.upsert_file(audio_file)

    assert await LocalProvider(db).acquire(track) is None


async def test_local_provider_ignores_deleted_file(db, track, audio_file):
    deleted = replace(audio_file, deleted_at="2026-01-01T00:00:00+00:00")
    await db.upsert_file(deleted)

    assert await LocalProvider(db).acquire(track) is None


async def test_local_provider_returns_none_without_files(db, track):
    assert await LocalProvider(db).acquire(track) is None


def test_ytdlp_search_command_uses_configured_count_and_cookies(tmp_path, track):
    provider = YtDlpProvider(
        tmp_path,
        cookies_file=Path("cookies.txt"),
        search_results=7,
    )

    args = provider.build_search_args(track)

    assert args[0] == "yt-dlp"
    assert "--flat-playlist" in args
    assert "--dump-single-json" in args
    assert "--no-progress" in args
    assert args[-1] == "ytsearch7:Tame Impala - The Less I Know the Better"
    assert args[args.index("--cookies") + 1] == "cookies.txt"


def test_ytdlp_download_command_uses_bestaudio(tmp_path, track):
    provider = YtDlpProvider(tmp_path)
    candidate = YouTubeCandidate(
        video_id="abc123def45",
        title=track.title,
        channel=track.artist,
        duration_s=216.0,
        url="https://www.youtube.com/watch?v=abc123def45",
    )

    args = provider.build_download_args(candidate, tmp_path)

    assert args[args.index("-f") + 1] == "bestaudio/best"
    assert "--extract-audio" not in args
    assert "--audio-format" not in args
    assert args[args.index("--print") + 1] == "after_move:filepath"
    assert f"{tmp_path}/%(id)s.%(ext)s" in args
    assert args[-1] == candidate.url


def test_ytdlp_search_command_without_cookies(tmp_path, track):
    args = YtDlpProvider(tmp_path).build_search_args(track)

    assert "--cookies" not in args


def _search_payload(track, *, duration=216.0, video_id="abc123def45") -> str:
    return json.dumps(
        {
            "entries": [
                {
                    "id": video_id,
                    "title": track.title,
                    "channel": track.artist,
                    "duration": duration,
                    "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
                }
            ]
        }
    )


async def test_ytdlp_acquire_returns_printed_path(tmp_path, track, monkeypatch):
    provider = YtDlpProvider(tmp_path, timeout_s=42, retry_backoff_s=0)
    captured: dict[str, object] = {}

    async def fake_run(args, timeout_s):
        captured["args"] = args
        captured["timeout_s"] = timeout_s
        if args[-1].startswith("ytsearch"):
            captured["search_args"] = args
            return 0, _search_payload(track), ""
        template = Path(args[args.index("--output") + 1])
        path = Path(str(template).replace("%(id)s", "abc123def45").replace("%(ext)s", "webm"))
        path.write_bytes(b"downloaded audio")
        captured["path"] = path
        return 0, f"[youtube] extracting\n{path}\n", ""

    async def fake_probe(path):
        return AudioProbe(
            codec="opus",
            bitrate=160_000,
            duration_s=216.0,
            sample_rate=48_000,
            size=2048,
        )

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)
    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.probe_audio", fake_probe)

    result = await provider.acquire(track)

    assert result == captured["path"]
    assert captured["timeout_s"] == 42
    assert "ytsearch5:Tame Impala - The Less I Know the Better" in captured["search_args"]


async def test_ytdlp_acquire_returns_none_on_failure(tmp_path, track, monkeypatch):
    async def fake_run(args, timeout_s):
        return 1, "", "ERROR: Sign in to confirm you're not a bot"

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)

    assert await YtDlpProvider(tmp_path).acquire(track) is None


async def test_ytdlp_acquire_returns_none_for_missing_output(tmp_path, track, monkeypatch):
    async def fake_run(args, timeout_s):
        if args[-1].startswith("ytsearch"):
            return 0, _search_payload(track), ""
        return 0, f"{tmp_path}/missing.m4a\n", ""

    async def fake_probe(path):
        return None

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)
    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.probe_audio", fake_probe)

    assert await YtDlpProvider(tmp_path).acquire(track) is None


async def test_ytdlp_acquire_survives_fake_run_output(tmp_path, track, monkeypatch):
    async def fake_run(args, timeout_s):
        return 0, "\n\n", ""

    monkeypatch.setattr("spotify_bot.audio.providers.ytdlp.run_command", fake_run)

    assert await YtDlpProvider(tmp_path).acquire(track) is None


async def test_streamrip_skips_without_config(tmp_path, track):
    provider = StreamripProvider(tmp_path, config_path=None, urls_for_track=None)

    assert await provider.acquire(track) is None


async def test_streamrip_skips_without_url_callback(tmp_path, track):
    provider = StreamripProvider(
        tmp_path, config_path=tmp_path / "streamrip.toml", urls_for_track=None
    )

    assert await provider.acquire(track) is None


async def test_streamrip_skips_without_urls(tmp_path, track):
    async def urls_for_track(item):
        return []

    provider = StreamripProvider(
        tmp_path, config_path=tmp_path / "streamrip.toml", urls_for_track=urls_for_track
    )

    assert await provider.acquire(track) is None


async def test_streamrip_uses_first_platform_url(tmp_path, track, monkeypatch):
    config = tmp_path / "streamrip.toml"
    config.write_text("", encoding="utf-8")
    urls = ["https://tidal.com/track/1", "https://qobuz.com/track/2"]
    calls: list[list[str]] = []

    async def urls_for_track(item):
        return urls

    async def fake_run(args, timeout_s):
        calls.append(args)
        (tmp_path / "track.flac").write_bytes(b"fLaC")
        return 0, "", ""

    monkeypatch.setattr("spotify_bot.audio.providers.streamrip.run_command", fake_run)
    provider = StreamripProvider(tmp_path, config_path=config, urls_for_track=urls_for_track)

    result = await provider.acquire(track)

    assert result == tmp_path / "track.flac"
    assert calls == [
        [
            "rip",
            "--config-path",
            str(config),
            "--no-db",
            "--no-progress",
            "-f",
            str(tmp_path),
            "url",
            urls[0],
        ]
    ]


async def test_streamrip_falls_back_to_next_url(tmp_path, track, monkeypatch):
    config = tmp_path / "streamrip.toml"
    config.write_text("", encoding="utf-8")
    urls = ["https://tidal.com/track/1", "https://qobuz.com/track/2"]
    calls: list[list[str]] = []

    async def urls_for_track(item):
        return urls

    async def fake_run(args, timeout_s):
        calls.append(args)
        if args[-1] == urls[0]:
            return 1, "", "download failed"
        (tmp_path / "second.mp3").write_bytes(b"ID3")
        return 0, "", ""

    monkeypatch.setattr("spotify_bot.audio.providers.streamrip.run_command", fake_run)
    provider = StreamripProvider(tmp_path, config_path=config, urls_for_track=urls_for_track)

    result = await provider.acquire(track)

    assert result == tmp_path / "second.mp3"
    assert [call[-1] for call in calls] == urls


async def test_streamrip_returns_none_when_no_audio_downloaded(tmp_path, track, monkeypatch):
    async def urls_for_track(item):
        return ["https://tidal.com/track/1"]

    async def fake_run(args, timeout_s):
        return 0, "", ""

    monkeypatch.setattr("spotify_bot.audio.providers.streamrip.run_command", fake_run)
    provider = StreamripProvider(
        tmp_path,
        config_path=tmp_path / "streamrip.toml",
        urls_for_track=urls_for_track,
    )

    assert await provider.acquire(track) is None


async def test_streamrip_picks_newest_audio_file(tmp_path, track, monkeypatch):
    old = tmp_path / "old.flac"
    old.write_bytes(b"old")
    os.utime(old, (1, 1))

    async def urls_for_track(item):
        return ["https://tidal.com/track/1"]

    async def fake_run(args, timeout_s):
        (tmp_path / "new.m4a").write_bytes(b"new")
        return 0, "", ""

    monkeypatch.setattr("spotify_bot.audio.providers.streamrip.run_command", fake_run)
    provider = StreamripProvider(
        tmp_path,
        config_path=tmp_path / "streamrip.toml",
        urls_for_track=urls_for_track,
    )

    assert await provider.acquire(track) == tmp_path / "new.m4a"


def test_build_providers_follows_settings_order(db, settings, tmp_path):
    settings.audio_provider_order = "ytdlp,local"

    chain = build_providers(db, settings, tmp_path)

    assert [provider.name for provider in chain] == ["ytdlp", "local"]


def test_build_providers_skips_unknown_names(db, settings, tmp_path):
    settings.audio_provider_order = "local,bogus,ytdlp"

    chain = build_providers(db, settings, tmp_path)

    assert [provider.name for provider in chain] == ["local", "ytdlp"]


def test_build_providers_includes_streamrip_when_configured(db, settings, tmp_path):
    settings.audio_provider_order = "local,streamrip,ytdlp"
    settings.streamrip_config = tmp_path / "streamrip.toml"

    chain = build_providers(db, settings, tmp_path)

    assert [provider.name for provider in chain] == ["local", "streamrip", "ytdlp"]
    assert isinstance(chain[1], StreamripProvider)
