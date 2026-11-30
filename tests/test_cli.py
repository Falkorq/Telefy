"""CLI command behavior: coverage, previews, publish, auth, doctor and backup."""

from __future__ import annotations

import asyncio
import csv
import json
import sys
import types
import wave
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramNetworkError
from pydantic import SecretStr, ValidationError
from typer.testing import CliRunner

from spotify_bot import cli
from spotify_bot.cli import app
from spotify_bot.config import Settings
from spotify_bot.coverage import CoverageReport
from spotify_bot.db import Database
from spotify_bot.models import AudioFile, Job, Post, Track, TrackSource
from spotify_bot.queue import JobQueue
from spotify_bot.scheduler import Scheduler
from spotify_bot.spotify.auth import SpotifyAuth, SpotifyTokens
from spotify_bot.spotify.matcher import MatchStep
from spotify_bot.spotify.poll import PollResult
from spotify_bot.telegram.health import HealthState

REPO_FONTS = Path(__file__).resolve().parents[1] / "FONTS"
CHANNEL = 200


class FakeSpotify:
    """Spotify client double returning prepared tracks."""

    def __init__(self, tracks: dict[str, Track] | None = None) -> None:
        self.tracks = tracks or {}
        self.requested: list[str] = []

    async def get_track(self, track_id: str) -> Track:
        self.requested.append(track_id)
        return self.tracks[track_id]


class FakeAcquirer:
    """Audio acquirer double recording which tracks it tried."""

    def __init__(self) -> None:
        self.requested: list[str] = []

    async def acquire(self, track: Track) -> None:
        self.requested.append(track.spotify_id)


class FakeContext:
    """The subset of the CLI context that commands touch, with real SQLite."""

    def __init__(
        self,
        settings: Settings,
        *,
        spotify: FakeSpotify | None = None,
        acquirer: FakeAcquirer | None = None,
        sender: object | None = None,
    ) -> None:
        self.settings = settings
        self.db = Database(settings.db_path)
        self.http = httpx.AsyncClient()
        self.spotify = spotify or FakeSpotify()
        self.auth = SpotifyAuth(self.db, settings, self.http)
        self.acquirer = acquirer or FakeAcquirer()
        self.queue = JobQueue(self.db)
        self.renderer = cli.render_card
        self.sender = sender
        self.opened = False
        self.closed = False

    async def open(self) -> None:
        await self.db.connect()
        await self.db.migrate()
        self.opened = True

    async def close(self) -> None:
        await self.http.aclose()
        await self.db.close()
        self.closed = True

    def poller(self) -> Any:
        return cli.SpotifyPoller(self.db, self.spotify, self.settings)


def _settings_with_fonts(settings: Settings) -> Settings:
    return settings.model_copy(update={"fonts_dir": REPO_FONTS})


def _seed_track(
    settings: Settings,
    track: Track,
    *,
    source: bool = True,
    job_kind: str | None = None,
    order_key: int = 0,
    available_at: str | None = None,
) -> None:
    async def seed() -> None:
        db = Database(settings.db_path)
        await db.connect()
        await db.migrate()
        try:
            await db.upsert_track(track)
            if source:
                await db.upsert_source(
                    TrackSource(
                        spotify_id=track.spotify_id,
                        collection_type="liked",
                        collection_id="liked",
                        collection_name="Избранное",
                        position=1,
                        added_at=track.added_at,
                    )
                )
            if job_kind is not None:
                await db.enqueue_job(
                    channel_id=settings.active_channel_id,
                    spotify_id=track.spotify_id,
                    kind=job_kind,  # type: ignore[arg-type]
                    order_key=order_key,
                    available_at=available_at,
                )
        finally:
            await db.close()

    asyncio.run(seed())


def _query_one(settings: Settings, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    async def query() -> dict[str, Any] | None:
        db = Database(settings.db_path)
        await db.connect()
        try:
            return await db.fetch_one(sql, params)
        finally:
            await db.close()

    return asyncio.run(query())


def _write_wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(8000)
        handle.writeframes(b"\x00\x00" * 400)
    return path


def _invoke(args: list[str], input_text: str | None = None) -> Any:
    return CliRunner().invoke(app, args, input=input_text)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_help() -> None:
    result = _invoke(["--help"])
    assert result.exit_code == 0
    assert "run" in result.output


def test_all_commands_are_registered() -> None:
    result = _invoke(["--help"])
    assert result.exit_code == 0
    for command in (
        "run",
        "auth",
        "poll",
        "scan",
        "coverage",
        "backfill",
        "render",
        "publish",
        "doctor",
        "backup",
    ):
        assert command in result.output


def test_error_text_does_not_echo_secret_values() -> None:
    with pytest.raises(ValidationError) as captured:
        Settings(
            tg_bot_token=SecretStr("super-secret-token"),
            tg_channel_id=1,
            tg_test_channel_id=2,
            tg_owner_id="not-an-int",  # type: ignore[arg-type]
            spotify_client_id="client",
            spotify_client_secret=SecretStr("super-secret-client"),
            _env_file=None,
        )

    text = cli._error_text(captured.value)

    assert "invalid configuration" in text
    assert "tg_owner_id" in text
    assert "super-secret-token" not in text
    assert "super-secret-client" not in text


# ---------------------------------------------------------------------------
# coverage
# ---------------------------------------------------------------------------


def test_coverage_json(monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track) -> None:
    _seed_track(settings, track)
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["coverage", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["total"] == 1
    assert payload["covered"] == 0
    assert payload["percent"] == 0.0
    assert payload["target"] == settings.coverage_target
    assert payload["target_met"] is False
    assert payload["by_step"] == {"isrc": 0, "normalized": 0, "fuzzy": 0}
    assert payload["posted"] == 0
    assert payload["missing"][0]["spotify_id"] == track.spotify_id


def test_coverage_json_percent_never_rounds_up() -> None:
    report = CoverageReport(
        total=133,
        covered=113,
        by_step={step: 0 for step in MatchStep},
        posted=0,
        missing=[],
        target=85,
    )

    payload = cli._coverage_json(report, None)

    assert payload["percent"] == 84.9
    assert payload["target_met"] is False


def test_coverage_csv_writes_missing_report(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    _seed_track(settings, track)
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["coverage", "--csv"])

    assert result.exit_code == 0, result.output
    path = settings.state_dir / "reports" / "missing.csv"
    assert path.is_file()
    assert "Spotify tracks: 1" in result.output
    assert "target: 85%" in result.output
    assert str(path) in result.output
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["spotify_id"] for row in rows] == [track.spotify_id]


def test_coverage_fetch_requests_missing_audio(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    _seed_track(settings, track)
    acquirer = FakeAcquirer()
    monkeypatch.setattr(
        cli, "build_context", lambda: FakeContext(settings, acquirer=acquirer)
    )

    result = _invoke(["coverage", "--fetch", "--json"])

    assert result.exit_code == 0, result.output
    assert acquirer.requested == [track.spotify_id]
    payload = json.loads(result.stdout)
    assert payload["total"] == 1
    assert "Fetching" not in result.stdout


def _seed_missing_tracks(settings: Settings, track: Track, count: int) -> list[Track]:
    tracks = [
        replace(
            track,
            spotify_id=f"sp-fetch-{index}",
            isrc=None,
            title=f"Song {index}",
            spotify_url=None,
            cover_url=None,
        )
        for index in range(count)
    ]

    async def seed() -> None:
        db = Database(settings.db_path)
        await db.connect()
        await db.migrate()
        try:
            for item in tracks:
                await db.upsert_track(item)
                await db.upsert_source(
                    TrackSource(
                        spotify_id=item.spotify_id,
                        collection_type="liked",
                        collection_id="liked",
                        collection_name="Избранное",
                        position=1,
                        added_at=item.added_at,
                    )
                )
        finally:
            await db.close()

    asyncio.run(seed())
    return tracks


def test_coverage_fetch_limit_caps_attempts(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    _seed_missing_tracks(settings, track, 3)
    acquirer = FakeAcquirer()
    monkeypatch.setattr(
        cli, "build_context", lambda: FakeContext(settings, acquirer=acquirer)
    )

    result = _invoke(["coverage", "--fetch", "--fetch-limit", "2", "--json"])

    assert result.exit_code == 0, result.output
    assert len(acquirer.requested) == 2
    assert "Fetch limit reached: 2" in result.stderr
    assert json.loads(result.stdout)["total"] == 3


def test_coverage_fetch_limit_zero_fetches_all(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    tracks = _seed_missing_tracks(settings, track, 3)
    acquirer = FakeAcquirer()
    monkeypatch.setattr(
        cli, "build_context", lambda: FakeContext(settings, acquirer=acquirer)
    )

    result = _invoke(["coverage", "--fetch", "--fetch-limit", "0", "--json"])

    assert result.exit_code == 0, result.output
    assert sorted(acquirer.requested) == sorted(item.spotify_id for item in tracks)
    assert "Fetch limit reached" not in result.stderr
    assert json.loads(result.stdout)["total"] == 3


def test_coverage_fetch_limit_zero_attempts_all_over_twenty(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    tracks = _seed_missing_tracks(settings, track, 21)
    acquirer = FakeAcquirer()
    monkeypatch.setattr(
        cli, "build_context", lambda: FakeContext(settings, acquirer=acquirer)
    )

    result = _invoke(["coverage", "--fetch", "--fetch-limit", "0", "--json"])

    assert result.exit_code == 0, result.output
    assert len(acquirer.requested) == 21
    assert sorted(acquirer.requested) == sorted(item.spotify_id for item in tracks)
    assert "Fetch limit reached" not in result.stderr
    assert json.loads(result.stdout)["total"] == 21


def test_coverage_fetch_limit_five_attempts_exactly_five(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    _seed_missing_tracks(settings, track, 21)
    acquirer = FakeAcquirer()
    monkeypatch.setattr(
        cli, "build_context", lambda: FakeContext(settings, acquirer=acquirer)
    )

    result = _invoke(["coverage", "--fetch", "--fetch-limit", "5", "--json"])

    assert result.exit_code == 0, result.output
    assert len(acquirer.requested) == 5
    assert "Fetch limit reached: 5" in result.stderr
    assert json.loads(result.stdout)["total"] == 21


# ---------------------------------------------------------------------------
# backfill / render previews
# ---------------------------------------------------------------------------


def test_backfill_dry_run_renders_cards_without_claiming(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    settings = _settings_with_fonts(settings)
    track = replace(track, cover_url=None)
    _seed_track(settings, track, job_kind="backfill")
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["backfill", "--dry-run", "--limit", "1"])

    assert result.exit_code == 0, result.output
    previews = sorted((settings.state_dir / "preview").glob("backfill-*.png"))
    assert len(previews) == 1
    assert str(previews[0]) in result.output
    job = _query_one(settings, "SELECT status FROM jobs")
    assert job is not None
    assert job["status"] == "pending"


def test_backfill_without_jobs_is_a_noop(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["backfill", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "No pending backfill jobs" in result.output


def test_backfill_dry_run_skips_jobs_not_yet_available(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    settings = _settings_with_fonts(settings)
    track = replace(track, cover_url=None)
    _seed_track(
        settings,
        track,
        job_kind="backfill",
        available_at="2999-01-01T00:00:00+00:00",
    )
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["backfill", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "No pending backfill jobs" in result.output
    assert not list((settings.state_dir / "preview").glob("backfill-*.png"))


def test_render_dry_run_three(monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path) -> None:
    settings = _settings_with_fonts(settings)
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))
    out = tmp_path / "cards"

    result = _invoke(["render", "--dry-run", "--out", str(out)])

    assert result.exit_code == 0, result.output
    names = sorted(path.name for path in out.glob("*.png"))
    assert names == [
        "card-01-normal.png",
        "card-02-long-title.png",
        "card-03-no-cover.png",
    ]
    for name in names:
        assert str(out / name) in result.output


def test_render_dry_run_with_spotify_url(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track, tmp_path: Path
) -> None:
    settings = _settings_with_fonts(settings)
    track = replace(track, cover_url=None)
    spotify = FakeSpotify({track.spotify_id: track})
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings, spotify=spotify))

    result = _invoke(
        [
            "render",
            "--dry-run",
            f"https://open.spotify.com/track/{track.spotify_id}",
            "--out",
            str(tmp_path / "cards"),
        ]
    )

    assert result.exit_code == 0, result.output
    assert len(list((tmp_path / "cards").glob("*.png"))) == 3
    assert spotify.requested == [track.spotify_id]


def test_render_dry_run_with_local_file(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    settings = _settings_with_fonts(settings)
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))
    audio = _write_wav(tmp_path / "song.wav")

    result = _invoke(["render", "--dry-run", str(audio), "--out", str(tmp_path / "cards")])

    assert result.exit_code == 0, result.output
    assert len(list((tmp_path / "cards").glob("*.png"))) == 3


def test_render_requires_dry_run(settings: Settings) -> None:
    result = _invoke(["render"])

    assert result.exit_code == 1
    assert "--dry-run" in result.output


# ---------------------------------------------------------------------------
# publish
# ---------------------------------------------------------------------------


def test_publish_dry_run_renders_next_job_without_sending(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    settings = _settings_with_fonts(settings)
    track = replace(track, cover_url=None)
    _seed_track(settings, track, job_kind="backfill")
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["publish", "--once", "--dry-run"])

    assert result.exit_code == 0, result.output
    previews = list((settings.state_dir / "preview").glob("publish-*.png"))
    assert len(previews) == 1
    assert "Dry run:" in result.output
    job = _query_one(settings, "SELECT status FROM jobs")
    assert job is not None and job["status"] == "pending"


def test_publish_requires_once(settings: Settings) -> None:
    result = _invoke(["publish"])

    assert result.exit_code == 1
    assert "--once" in result.output


def test_publish_once_claims_and_publishes(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    _seed_track(settings, track, job_kind="backfill")
    published: list[Job] = []

    class FakeService:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def publish_job(self, job: Job) -> Post:
            published.append(job)
            return Post(
                channel_id=job.channel_id,
                post_key=f"spotify:{job.spotify_id}",
                spotify_id=job.spotify_id,
                photo_message_id=10,
                audio_message_id=11,
            )

    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings, sender=object()))
    monkeypatch.setattr(cli, "PublishService", FakeService)

    result = _invoke(["publish", "--once"])

    assert result.exit_code == 0, result.output
    assert len(published) == 1
    assert published[0].spotify_id == track.spotify_id
    assert "Published spotify:" in result.output
    job = _query_one(settings, "SELECT status FROM jobs")
    assert job is not None and job["status"] == "processing"


def test_publish_once_resets_cadence_so_scheduler_does_not_double_post(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    settings = _settings_with_fonts(settings)
    second = replace(
        track, spotify_id="sp-track-2", title="Second track"
    )
    _seed_track(settings, track, job_kind="backfill")
    _seed_track(settings, second, job_kind="backfill")
    published: list[Job] = []

    class FakeService:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def publish_job(self, job: Job) -> Post:
            published.append(job)
            return Post(
                channel_id=job.channel_id,
                post_key=f"spotify:{job.spotify_id}",
                spotify_id=job.spotify_id,
                photo_message_id=10,
                audio_message_id=11,
            )

    monkeypatch.setattr(
        cli, "build_context", lambda: FakeContext(settings, sender=object())
    )
    monkeypatch.setattr(cli, "PublishService", FakeService)

    result = _invoke(["publish", "--once"])

    assert result.exit_code == 0, result.output
    assert len(published) == 1

    async def tick() -> int:
        db = Database(settings.db_path)
        await db.connect()
        await db.migrate()
        try:
            assert float(
                await db.get_state(f"last_backfill_at:{CHANNEL}")
            )
            assert float(
                await db.get_state(f"last_steady_at:{CHANNEL}")
            )

            class FakePublisher:
                sender = None
                calls = 0

                async def publish_job(self, job: Job) -> Post:
                    self.calls += 1
                    return Post(channel_id=job.channel_id, post_key="test")

            publisher = FakePublisher()
            scheduler = Scheduler(
                db,
                JobQueue(db),
                publisher,  # type: ignore[arg-type]
                SimpleNamespace(),  # type: ignore[arg-type]
                settings,
                HealthState(),
            )
            await scheduler.publish_tick()
            return publisher.calls
        finally:
            await db.close()

    assert asyncio.run(tick()) == 0


def test_publish_spotify_creates_manual_job_and_persists_track(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    spotify = FakeSpotify({track.spotify_id: track})
    published: list[Job] = []

    class FakeService:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def publish_job(self, job: Job) -> Post:
            published.append(job)
            return Post(
                channel_id=job.channel_id,
                post_key=f"spotify:{job.spotify_id}",
                spotify_id=job.spotify_id,
                photo_message_id=10,
                audio_message_id=11,
            )

    monkeypatch.setattr(
        cli, "build_context", lambda: FakeContext(settings, spotify=spotify, sender=object())
    )
    monkeypatch.setattr(cli, "PublishService", FakeService)

    result = _invoke(
        [
            "publish",
            "--once",
            "--spotify",
            f"https://open.spotify.com/track/{track.spotify_id}",
        ]
    )

    assert result.exit_code == 0, result.output
    assert spotify.requested == [track.spotify_id]
    assert len(published) == 1
    assert published[0].kind == "manual"
    assert published[0].priority == 100
    row = _query_one(settings, "SELECT title FROM tracks WHERE spotify_id=?", (track.spotify_id,))
    assert row is not None and row["title"] == track.title


def test_publish_spotify_already_posted_is_a_noop(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    async def seed() -> None:
        db = Database(settings.db_path)
        await db.connect()
        await db.migrate()
        try:
            await db.upsert_track(track)
            await db.insert_post(
                Post(
                    channel_id=CHANNEL,
                    post_key=f"spotify:{track.spotify_id}",
                    spotify_id=track.spotify_id,
                )
            )
        finally:
            await db.close()

    asyncio.run(seed())
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings, sender=object()))

    result = _invoke(["publish", "--once", "--spotify", track.spotify_id])

    assert result.exit_code == 0, result.output
    assert "Already posted" in result.output


# ---------------------------------------------------------------------------
# auth / poll / scan
# ---------------------------------------------------------------------------


def test_auth_saves_tokens_from_redirect_url(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    calls: list[tuple[str, str]] = []

    async def fake_exchange(
        settings_arg: Settings, code: str, verifier: str, http: httpx.AsyncClient
    ) -> SpotifyTokens:
        calls.append((code, verifier))
        return SpotifyTokens(access_token="access", refresh_token="refresh", expires_at=1.0)

    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))
    monkeypatch.setattr(cli, "exchange_code", fake_exchange)
    monkeypatch.setattr(cli.secrets, "token_urlsafe", lambda _size: "fixed-state")

    result = _invoke(
        ["auth"],
        input_text=(
            "http://127.0.0.1:8888/callback"
            "?code=auth-code&state=fixed-state\n"
        ),
    )

    assert result.exit_code == 0, result.output
    assert "accounts.spotify.com/authorize" in result.output
    assert calls and calls[0][0] == "auth-code"
    stored = _query_one(settings, "SELECT value FROM auth WHERE key='spotify_tokens'")
    assert stored is not None
    payload = json.loads(stored["value"])
    assert payload["refresh_token"] == "refresh"
    assert payload["access_token"] == "access"


def test_auth_code_rejects_state_mismatch() -> None:
    with pytest.raises(ValueError, match="state"):
        cli._auth_code(
            "http://127.0.0.1:8888/callback?code=abc&state=wrong", "expected"
        )


def test_poll_prints_result(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    class FakePoller:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def poll(self, channel_id: int) -> PollResult:
            return PollResult(added=1, updated=2, enqueued=3, cancelled=4)

    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))
    monkeypatch.setattr(cli, "SpotifyPoller", FakePoller)

    result = _invoke(["poll"])

    assert result.exit_code == 0, result.output
    assert "added=1" in result.output
    assert "updated=2" in result.output
    assert "enqueued=3" in result.output
    assert "cancelled=4" in result.output


def test_scan_indexes_audio_and_skips_junk(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    audio = _write_wav(settings.inbox_dir / "song.wav")
    (settings.inbox_dir / "notes.txt").write_text("not audio", encoding="utf-8")
    (settings.inbox_dir / "broken.mp3").write_bytes(b"not an audio file")
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["scan"])

    assert result.exit_code == 0, result.output
    assert "Indexed 1 audio file" in result.output
    assert "broken.mp3" in result.output
    row = _query_one(settings, "SELECT path FROM files WHERE path=?", (str(audio),))
    assert row is not None


def test_scan_preserves_an_existing_match(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    audio = _write_wav(settings.inbox_dir / "matched.wav")

    async def seed() -> None:
        db = Database(settings.db_path)
        await db.connect()
        await db.migrate()
        try:
            await db.upsert_track(track)
            await db.upsert_file(
                AudioFile(
                    path=audio,
                    matched_spotify_id=track.spotify_id,
                    title="Old title",
                    artist="Old artist",
                )
            )
        finally:
            await db.close()

    asyncio.run(seed())
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["scan"])

    assert result.exit_code == 0, result.output
    row = _query_one(
        settings,
        "SELECT matched_spotify_id FROM files WHERE path=?",
        (str(audio),),
    )
    assert row is not None and row["matched_spotify_id"] == track.spotify_id


def test_scan_does_not_resurrect_a_soft_deleted_file(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, track: Track
) -> None:
    audio = _write_wav(settings.inbox_dir / "deleted.wav")
    created_at = "2024-01-02T03:04:05+00:00"
    deleted_at = "2026-01-01T00:00:00+00:00"

    async def seed() -> None:
        db = Database(settings.db_path)
        await db.connect()
        await db.migrate()
        try:
            await db.upsert_track(track)
            await db.upsert_file(
                AudioFile(
                    path=audio,
                    matched_spotify_id=track.spotify_id,
                    created_at=created_at,
                    deleted_at=deleted_at,
                )
            )
        finally:
            await db.close()

    asyncio.run(seed())
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["scan"])

    assert result.exit_code == 0, result.output
    row = _query_one(
        settings,
        "SELECT matched_spotify_id, created_at, deleted_at FROM files WHERE path=?",
        (str(audio),),
    )
    assert row is not None
    assert row["matched_spotify_id"] == track.spotify_id
    assert row["created_at"] == created_at
    assert row["deleted_at"] == deleted_at


# ---------------------------------------------------------------------------
# doctor / backup / run
# ---------------------------------------------------------------------------


def _patch_doctor_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_find_executable", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_disk_check", lambda path: cli.Check("disk", True, "20 GB free"))


def test_doctor_reports_checks_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings = _settings_with_fonts(settings)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    async def fake_admin(_settings: Settings) -> cli.Check:
        return cli.Check("channel admin", True, "bot is an administrator")

    monkeypatch.setattr(cli, "_check_channel_admin", fake_admin)
    _patch_doctor_tools(monkeypatch)

    result = _invoke(["doctor"])

    assert result.exit_code == 0, result.output
    for line in (
        "[ok] config",
        "[ok] fonts",
        "[ok] ffmpeg",
        "[ok] database",
        "[ok] channel admin",
    ):
        assert line in result.output
    assert "0 failure" in result.output


def test_doctor_prod_enabled_is_ok_not_warning(
    monkeypatch: pytest.MonkeyPatch, settings: Settings, tmp_path: Path
) -> None:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t9999999999\tSAPISID\tvalue\n"
        ".youtube.com\tTRUE\t/\tTRUE\t9999999999\tLOGIN_INFO\tvalue\n",
        encoding="utf-8",
    )
    settings = _settings_with_fonts(settings).model_copy(
        update={"prod_enabled": True, "ytdlp_cookies_file": cookies}
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    async def fake_admin(_settings: Settings) -> cli.Check:
        return cli.Check("channel admin", True, "ok")

    monkeypatch.setattr(cli, "_check_channel_admin", fake_admin)
    _patch_doctor_tools(monkeypatch)

    result = _invoke(["doctor"])

    assert result.exit_code == 0, result.output
    assert "[ok] config" in result.output
    assert "PROD_ENABLED is on" in result.output
    assert "[warn] config" not in result.output
    assert "0 warning" in result.output


def test_doctor_fails_on_missing_fonts(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    async def fake_admin(_settings: Settings) -> cli.Check:
        return cli.Check("channel admin", True, "ok")

    monkeypatch.setattr(cli, "_check_channel_admin", fake_admin)
    _patch_doctor_tools(monkeypatch)

    result = _invoke(["doctor"])

    assert result.exit_code == 1, result.output
    assert "[fail] fonts" in result.output
    assert "1 failure" in result.output


def test_cookies_check_warns_without_login_info(settings: Settings, tmp_path: Path) -> None:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text(
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t9999999999\tSAPISID\tvalue\n",
        encoding="utf-8",
    )
    settings.ytdlp_cookies_file = cookies

    check = cli._cookies_check(settings)

    assert check.ok is True
    assert check.warning is True
    assert "LOGIN_INFO" in check.detail


def test_cookies_check_fails_for_missing_file(settings: Settings, tmp_path: Path) -> None:
    settings.ytdlp_cookies_file = tmp_path / "missing-cookies.txt"

    check = cli._cookies_check(settings)

    assert check.ok is False
    assert "missing" in check.detail


def test_doctor_missing_ffmpeg_fails(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings = _settings_with_fonts(settings)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    async def fake_admin(_settings: Settings) -> cli.Check:
        return cli.Check("channel admin", True, "ok")

    monkeypatch.setattr(cli, "_check_channel_admin", fake_admin)
    monkeypatch.setattr(
        cli, "_find_executable", lambda name: None if name == "ffmpeg" else f"/usr/bin/{name}"
    )
    monkeypatch.setattr(cli, "_disk_check", lambda path: cli.Check("disk", True, "20 GB free"))

    result = _invoke(["doctor"])

    assert result.exit_code == 1, result.output
    assert "[fail] ffmpeg" in result.output


def test_doctor_channel_warning_does_not_fail(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    settings = _settings_with_fonts(settings)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    async def fake_admin(_settings: Settings) -> cli.Check:
        return cli.Check("channel admin", True, "could not verify: offline", warning=True)

    monkeypatch.setattr(cli, "_check_channel_admin", fake_admin)
    _patch_doctor_tools(monkeypatch)

    result = _invoke(["doctor"])

    assert result.exit_code == 0, result.output
    assert "[warn] channel admin" in result.output


def test_disk_check_warns_below_two_gb(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setattr(
        cli.shutil,
        "disk_usage",
        lambda path: SimpleNamespace(total=10 * 1024**3, used=9 * 1024**3, free=1024**3),
    )

    check = cli._disk_check(settings.state_dir)

    assert check.ok is True
    assert check.warning is True
    assert "GB free" in check.detail


def _install_fake_bot(
    monkeypatch: pytest.MonkeyPatch,
    member: Any = None,
    *,
    error: Exception | None = None,
) -> None:
    class FakeBot:
        def __init__(self, token: str, session: Any = None) -> None:
            self.token = token
            self._provided_session = session
            self.session = SimpleNamespace(close=self.close)

        async def close(self) -> None:
            if self._provided_session is not None:
                await self._provided_session.close()

        async def get_me(self) -> Any:
            if error is not None:
                raise error
            return SimpleNamespace(id=42, username="test_bot")

        async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
            return member

    monkeypatch.setattr(cli, "Bot", FakeBot)


def test_channel_admin_check_accepts_admin_with_permissions(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    member = SimpleNamespace(
        status=ChatMemberStatus.ADMINISTRATOR,
        can_post_messages=True,
        can_delete_messages=True,
    )
    _install_fake_bot(monkeypatch, member)

    check = asyncio.run(cli._check_channel_admin(settings))

    assert check.ok is True
    assert check.warning is False
    assert "can post" in check.detail


def test_channel_admin_check_rejects_regular_member(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    member = SimpleNamespace(status=ChatMemberStatus.MEMBER)
    _install_fake_bot(monkeypatch, member)

    check = asyncio.run(cli._check_channel_admin(settings))

    assert check.ok is False
    assert "member" in check.detail


def test_channel_admin_check_requires_delete_permission(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    member = SimpleNamespace(
        status=ChatMemberStatus.ADMINISTRATOR,
        can_post_messages=True,
        can_delete_messages=False,
    )
    _install_fake_bot(monkeypatch, member)

    check = asyncio.run(cli._check_channel_admin(settings))

    assert check.ok is False
    assert "delete" in check.detail


def test_channel_admin_network_error_is_a_warning(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    error = TelegramNetworkError(
        SimpleNamespace(__api_method__="getMe"), "offline"
    )
    _install_fake_bot(monkeypatch, None, error=error)

    check = asyncio.run(cli._check_channel_admin(settings))

    assert check.ok is True
    assert check.warning is True
    assert "could not verify" in check.detail


def test_make_bot_uses_local_bot_api_session(settings: Settings) -> None:
    local = settings.model_copy(
        update={
            "tg_bot_token": SecretStr("123456:test-token"),
            "use_local_bot_api": True,
            "local_bot_api_url": "http://telegram-bot-api:8081",
        }
    )

    bot = cli._make_bot(local)

    try:
        assert isinstance(bot.session, AiohttpSession)
        assert "telegram-bot-api:8081" in bot.session.api.base
    finally:
        asyncio.run(bot.session.close())


def test_make_bot_uses_public_api_when_local_disabled(settings: Settings) -> None:
    public = settings.model_copy(
        update={
            "tg_bot_token": SecretStr("123456:test-token"),
            "use_local_bot_api": False,
        }
    )

    bot = cli._make_bot(public)

    try:
        assert "api.telegram.org" in bot.session.api.base
    finally:
        asyncio.run(bot.session.close())


def test_backup_writes_a_database_copy(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(settings))

    result = _invoke(["backup"])

    assert result.exit_code == 0, result.output
    backups = list((settings.state_dir / "backup").glob("spotify-*.sqlite3"))
    assert len(backups) == 1
    assert str(backups[0]) in result.output
    state = _query_one(
        settings, "SELECT value FROM runtime_state WHERE key='last_backup_at'"
    )
    assert state is not None


def test_run_calls_lazy_run_bot(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    calls: list[Settings] = []
    module = types.ModuleType("spotify_bot.telegram.bot")
    module.run_bot = lambda value: calls.append(value)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "spotify_bot.telegram.bot", module)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    result = _invoke(["run"])

    assert result.exit_code == 0, result.output
    assert calls == [settings]
