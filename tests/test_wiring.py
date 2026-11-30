"""Bot wiring: dispatcher, provider chain, Bot API mode and container files."""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess
import tomllib
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.types import Audio, Chat, Document, Message, User
from pydantic import SecretStr

from spotify_bot.audio.providers.local import LocalProvider
from spotify_bot.audio.providers.streamrip import StreamripProvider
from spotify_bot.audio.providers.ytdlp import YtDlpProvider
from spotify_bot.config import Settings
from spotify_bot.db import Database
from spotify_bot.telegram import bot as bot_module
from spotify_bot.telegram.bot import (
    build_bot,
    build_provider_chain,
    build_runtime,
    build_urls_for_track,
    check_channel_access,
    create_dispatcher,
)
from spotify_bot.telegram.links import CAPTION_MARKER
from spotify_bot.telegram.manual import IngestOutcome, IngestRequest
from spotify_bot.telegram.sender import TelegramSender

REPO_ROOT = Path(__file__).resolve().parents[1]
BOT_ID = 999


class RecordingManual:
    """Capture the requests the dispatcher hands to ManualIngest."""

    def __init__(self) -> None:
        self.requests: list[IngestRequest] = []

    async def handle(self, req: IngestRequest) -> IngestOutcome:
        self.requests.append(req)
        return IngestOutcome("queued", None, "ok")


class FakeAccessBot:
    """Minimal get_chat_member double."""

    def __init__(
        self,
        member: Any = None,
        error: Exception | None = None,
    ) -> None:
        self.member = member
        self.error = error
        self.calls: list[tuple[int, int]] = []

    async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
        self.calls.append((chat_id, user_id))
        if self.error is not None:
            raise self.error
        return self.member


def make_message(
    *,
    chat_id: int = 200,
    message_id: int = 10,
    text: str | None = None,
    caption: str | None = None,
    audio: Audio | None = None,
    document: Document | None = None,
    via_bot: User | None = None,
    from_user: User | None = None,
) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type=ChatType.CHANNEL),
        text=text,
        caption=caption,
        audio=audio,
        document=document,
        via_bot=via_bot,
        from_user=from_user,
    )


def handler_for(dispatcher: Any) -> Any:
    return next(
        handler.callback
        for handler in dispatcher.channel_post.handlers
        if handler.callback.__name__ == "on_channel_post"
    )


async def dispatch(
    dispatcher: Any,
    message: Message,
    *,
    update_id: int = 1,
    bot_id: int = BOT_ID,
) -> None:
    await handler_for(dispatcher)(
        message=message,
        bot=SimpleNamespace(id=bot_id),
        event_update=SimpleNamespace(update_id=update_id),
    )


def test_dispatcher_has_channel_post(settings: Settings) -> None:
    dp = create_dispatcher(settings, RecordingManual())

    assert any(
        handler.callback.__name__ == "on_channel_post"
        for handler in dp.channel_post.handlers
    )


async def test_audio_post_builds_ingest_request(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(
        audio=Audio(
            file_id="audio-file",
            file_unique_id="audio-unique",
            duration=180,
            mime_type="audio/mpeg",
            file_name="track.mp3",
        )
    )

    await dispatch(dp, message, update_id=77)

    assert len(manual.requests) == 1
    req = manual.requests[0]
    assert req.channel_id == settings.active_channel_id
    assert req.message_id == 10
    assert req.update_id == 77
    assert req.audio_file_id == "audio-file"
    assert req.document_file_id is None
    assert req.file_unique_id == "audio-unique"
    assert req.mime_type == "audio/mpeg"
    assert req.file_name == "track.mp3"


async def test_queued_manual_drop_wakes_publisher(settings: Settings) -> None:
    manual = RecordingManual()
    triggered = asyncio.Event()

    async def on_queued() -> None:
        triggered.set()

    dp = create_dispatcher(settings, manual, on_queued=on_queued)
    message = make_message(
        audio=Audio(
            file_id="audio-file",
            file_unique_id="audio-unique",
            duration=180,
        )
    )

    await dispatch(dp, message)
    await asyncio.wait_for(triggered.wait(), timeout=1)

    assert triggered.is_set()


async def test_spotify_link_text_post_is_forwarded(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(text="https://open.spotify.com/track/abc123?si=x")

    await dispatch(dp, message)

    assert len(manual.requests) == 1
    assert manual.requests[0].text == "https://open.spotify.com/track/abc123?si=x"
    assert manual.requests[0].audio_file_id is None
    assert manual.requests[0].file_unique_id is None


async def test_audio_document_with_caption_link(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(
        caption="spotify:track:abc123",
        document=Document(
            file_id="doc-file",
            file_unique_id="doc-unique",
            file_name="track.flac",
            mime_type="audio/flac",
        ),
    )

    await dispatch(dp, message)

    assert len(manual.requests) == 1
    req = manual.requests[0]
    assert req.document_file_id == "doc-file"
    assert req.audio_file_id is None
    assert req.file_unique_id == "doc-unique"
    assert req.text == "spotify:track:abc123"


async def test_ogg_document_without_mime_is_accepted(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(
        document=Document(
            file_id="doc-file",
            file_unique_id="doc-unique",
            file_name="track.ogg",
        )
    )

    await dispatch(dp, message)

    assert len(manual.requests) == 1


async def test_other_channel_is_ignored(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(
        chat_id=settings.active_channel_id + 1,
        audio=Audio(file_id="a", file_unique_id="u", duration=1),
    )

    await dispatch(dp, message)

    assert manual.requests == []


async def test_own_post_via_bot_is_ignored(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(
        audio=Audio(file_id="a", file_unique_id="u", duration=1),
        via_bot=User(id=BOT_ID, is_bot=True, first_name="bot"),
    )

    await dispatch(dp, message)

    assert manual.requests == []


async def test_own_post_from_bot_is_ignored(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(
        audio=Audio(file_id="a", file_unique_id="u", duration=1),
        from_user=User(id=BOT_ID, is_bot=True, first_name="bot"),
    )

    await dispatch(dp, message)

    assert manual.requests == []


async def test_caption_marker_is_ignored(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(
        caption=f"yui.fm{CAPTION_MARKER}",
        audio=Audio(file_id="a", file_unique_id="u", duration=1),
    )

    await dispatch(dp, message)

    assert manual.requests == []


async def test_non_audio_document_is_ignored(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(
        document=Document(
            file_id="doc-file",
            file_unique_id="doc-unique",
            file_name="notes.pdf",
            mime_type="application/pdf",
        )
    )

    await dispatch(dp, message)

    assert manual.requests == []


async def test_plain_text_without_link_is_ignored(settings: Settings) -> None:
    manual = RecordingManual()
    dp = create_dispatcher(settings, manual)
    message = make_message(text="hello channel")

    await dispatch(dp, message)

    assert manual.requests == []


async def test_outcome_is_logged(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    dp = create_dispatcher(settings, RecordingManual())
    message = make_message(text="https://open.spotify.com/track/abc123")

    with caplog.at_level(logging.INFO, logger="spotify_bot.telegram.bot"):
        await dispatch(dp, message)

    assert "queued" in caplog.text


async def test_provider_chain_follows_configured_order(settings: Settings) -> None:
    configured = settings.model_copy(
        update={"audio_provider_order": "ytdlp, local ,unknown"}
    )
    database = Database(configured.db_path)

    async with httpx.AsyncClient() as http:
        chain = build_provider_chain(configured, database, http)

    assert [provider.name for provider in chain] == ["ytdlp", "local"]
    assert isinstance(chain[0], YtDlpProvider)
    assert isinstance(chain[1], LocalProvider)


async def test_provider_chain_can_include_streamrip(settings: Settings) -> None:
    configured = settings.model_copy(update={"audio_provider_order": "streamrip"})
    database = Database(configured.db_path)

    async with httpx.AsyncClient() as http:
        chain = build_provider_chain(configured, database, http)

    assert len(chain) == 1
    assert isinstance(chain[0], StreamripProvider)


async def test_provider_chain_streamrip_without_config_is_inert(
    settings: Settings, track: Any
) -> None:
    configured = settings.model_copy(update={"audio_provider_order": "streamrip"})
    database = Database(configured.db_path)

    async with httpx.AsyncClient() as http:
        chain = build_provider_chain(configured, database, http)

    assert len(chain) == 1
    provider = chain[0]
    assert isinstance(provider, StreamripProvider)
    assert provider.config_path is None
    assert await provider.acquire(track) is None


async def test_provider_chain_streamrip_uses_configured_path(
    settings: Settings,
) -> None:
    config = settings.state_dir / "streamrip.toml"
    config.write_text("", encoding="utf-8")
    configured = settings.model_copy(
        update={
            "audio_provider_order": "streamrip",
            "streamrip_config": config,
        }
    )
    database = Database(configured.db_path)

    async with httpx.AsyncClient() as http:
        chain = build_provider_chain(configured, database, http)

    assert len(chain) == 1
    assert isinstance(chain[0], StreamripProvider)
    assert chain[0].config_path == config


async def test_urls_for_track_returns_real_tidal_qobuz_deezer(
    settings: Settings, track: Any
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["url"] == track.spotify_url
        return httpx.Response(
            200,
            json={
                "linksByPlatform": {
                    "tidal": {"url": "https://tidal.example/track/1"},
                    "qobuz": {"url": "https://qobuz.example/track/1"},
                    "deezer": {"url": "https://deezer.example/track/1"},
                }
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as http:
        lookup = build_urls_for_track(http)
        urls = await lookup(track)

    assert urls == [
        "https://tidal.example/track/1",
        "https://qobuz.example/track/1",
        "https://deezer.example/track/1",
    ]


async def test_urls_for_track_without_spotify_url(
    settings: Settings, track: Any
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Odesli must not be called without a Spotify URL")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as http:
        lookup = build_urls_for_track(http)
        assert await lookup(replace(track, spotify_url=None)) == []


async def test_urls_for_track_respects_odesli_disabled(
    settings: Settings, track: Any
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Odesli must not be called when disabled")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    ) as http:
        lookup = build_urls_for_track(http, odesli_enabled=False)
        assert await lookup(track) == []


async def test_build_bot_uses_local_bot_api(settings: Settings) -> None:
    configured = settings.model_copy(
        update={"tg_bot_token": SecretStr("123456:test-token")}
    )
    bot = build_bot(configured)
    try:
        assert (
            bot.session.api.base
            == "http://telegram-bot-api:8081/bot{token}/{method}"
        )
    finally:
        await bot.session.close()


async def test_build_bot_uses_public_api_when_local_is_disabled(
    settings: Settings,
) -> None:
    public = settings.model_copy(
        update={
            "tg_bot_token": SecretStr("123456:test-token"),
            "use_local_bot_api": False,
        }
    )
    bot = build_bot(public)
    try:
        assert bot.session.api.base == "https://api.telegram.org/bot{token}/{method}"
    finally:
        await bot.session.close()


async def test_build_runtime_wires_all_services(settings: Settings) -> None:
    configured = settings.model_copy(
        update={"tg_bot_token": SecretStr("123456:test-token")}
    )
    database = Database(configured.db_path)
    http = httpx.AsyncClient()
    bot = build_bot(configured)
    sender = TelegramSender(bot, http, configured)
    try:
        runtime = build_runtime(configured, database, http, bot, sender)

        assert runtime.scheduler.channel_id == configured.active_channel_id
        assert runtime.scheduler.publish is runtime.publish
        assert runtime.scheduler.poller is runtime.poller
        assert runtime.scheduler.health is runtime.health
        assert runtime.manual.db is database
        assert runtime.queue.db is database
        assert runtime.control_handlers is not None
        assert runtime.emoji is not None
        assert any(
            handler.callback.__name__ == "on_channel_post"
            for handler in runtime.dispatcher.channel_post.handlers
        )
        assert any(
            handler.callback.__name__ == "on_start"
            for handler in runtime.dispatcher.message.handlers
        )
    finally:
        await bot.session.close()
        await http.aclose()


def test_module_entrypoint_routes_run_to_the_bot(monkeypatch: Any) -> None:
    import spotify_bot.__main__ as entrypoint

    started: list[object] = []
    monkeypatch.setattr("spotify_bot.config.get_settings", lambda: "settings")
    monkeypatch.setattr(
        "spotify_bot.telegram.bot.run_bot", started.append
    )
    monkeypatch.setattr(entrypoint.sys, "argv", ["spotify_bot", "run"])

    entrypoint.main()

    assert started == ["settings"]


async def test_run_bot_recovers_before_first_poll(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    health = SimpleNamespace(last_error=None)

    class FakeScheduler:
        async def startup_recovery(self) -> None:
            events.append("startup_recovery")

        async def poll_tick(self) -> None:
            events.append("poll_tick")

        def start(self) -> None:
            events.append("scheduler.start")

        def shutdown(self) -> None:
            events.append("scheduler.shutdown")

    class FakeDispatcher:
        async def start_polling(self, bot: Any) -> None:
            events.append("polling")

    class FakeBot:
        def __init__(self) -> None:
            self.session = SimpleNamespace(close=self._close)

        async def _close(self) -> None:
            events.append("bot.close")

    class FakeHttp:
        async def aclose(self) -> None:
            events.append("http.close")

    class FakeDatabase:
        def __init__(self, path: Any) -> None:
            self.path = path

        async def connect(self) -> None:
            events.append("db.connect")

        async def migrate(self) -> None:
            events.append("db.migrate")

        async def close(self) -> None:
            events.append("db.close")

    class FakeSender:
        async def notify_owner(self, text: str) -> None:
            events.append("notify_owner")

    class FakeRunner:
        async def cleanup(self) -> None:
            events.append("health.cleanup")

    async def noop() -> None:
        return None

    runtime = SimpleNamespace(
        scheduler=FakeScheduler(),
        health=health,
        dispatcher=FakeDispatcher(),
        control=SimpleNamespace(bootstrap=noop),
        emoji=SimpleNamespace(load=noop),
    )

    async def fake_startup_checks(*args: Any, **kwargs: Any) -> None:
        events.append("startup_checks")

    async def fake_start_health_server(state: Any) -> FakeRunner:
        assert state is health
        events.append("health.start")
        return FakeRunner()

    async def fake_drop_webhook(bot: Any) -> None:
        events.append("drop_webhook")

    monkeypatch.setattr(bot_module, "Database", FakeDatabase)
    monkeypatch.setattr(
        bot_module.httpx,
        "AsyncClient",
        lambda **kwargs: FakeHttp(),
    )
    monkeypatch.setattr(bot_module, "build_bot", lambda settings: FakeBot())
    monkeypatch.setattr(
        bot_module, "TelegramSender", lambda *args, **kwargs: FakeSender()
    )
    monkeypatch.setattr(
        bot_module, "build_runtime", lambda *args, **kwargs: runtime
    )
    monkeypatch.setattr(bot_module, "_startup_checks", fake_startup_checks)
    monkeypatch.setattr(
        bot_module, "start_health_server", fake_start_health_server
    )
    monkeypatch.setattr(bot_module, "_drop_webhook", fake_drop_webhook)

    await bot_module._run_bot(settings)

    assert events == [
        "db.connect",
        "db.migrate",
        "startup_checks",
        "startup_recovery",
        "scheduler.start",
        "health.start",
        "poll_tick",
        "drop_webhook",
        "polling",
        "scheduler.shutdown",
        "health.cleanup",
        "bot.close",
        "http.close",
        "db.close",
    ]


async def test_channel_creator_enum_status_has_access() -> None:
    bot = FakeAccessBot(SimpleNamespace(status=ChatMemberStatus.CREATOR))

    assert await check_channel_access(bot, 200, BOT_ID) is None


async def test_channel_administrator_enum_status_has_access() -> None:
    bot = FakeAccessBot(
        SimpleNamespace(
            status=ChatMemberStatus.ADMINISTRATOR,
            can_post_messages=True,
            can_delete_messages=True,
        )
    )

    assert await check_channel_access(bot, 200, BOT_ID) is None


async def test_channel_creator_has_access() -> None:
    bot = FakeAccessBot(SimpleNamespace(status="creator"))

    assert await check_channel_access(bot, 200, BOT_ID) is None
    assert bot.calls == [(200, BOT_ID)]


async def test_channel_administrator_needs_post_and_delete() -> None:
    bot = FakeAccessBot(
        SimpleNamespace(
            status="administrator",
            can_post_messages=True,
            can_delete_messages=True,
        )
    )

    assert await check_channel_access(bot, 200, BOT_ID) is None


async def test_channel_administrator_without_delete_is_rejected() -> None:
    bot = FakeAccessBot(
        SimpleNamespace(
            status="administrator",
            can_post_messages=True,
            can_delete_messages=False,
        )
    )

    problem = await check_channel_access(bot, 200, BOT_ID)

    assert problem is not None
    assert "can_delete_messages" in problem


async def test_regular_member_is_rejected() -> None:
    bot = FakeAccessBot(SimpleNamespace(status="member"))

    problem = await check_channel_access(bot, 200, BOT_ID)

    assert problem is not None
    assert "administrator" in problem


async def test_get_chat_member_failure_is_reported() -> None:
    bot = FakeAccessBot(error=RuntimeError("boom"))

    problem = await check_channel_access(bot, 200, BOT_ID)

    assert problem is not None
    assert "getChatMember" in problem


def test_dockerfile_is_non_root_and_has_audio_tools() -> None:
    text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "python:3.12-slim" in text
    assert "ffmpeg" in text
    assert "deno" in text.lower()
    assert "USER app" in text
    assert "FONTS" in text
    assert 'CMD ["run"]' in text
    assert "yt-dlp[default]==" in text
    assert "ARG TARGETARCH=amd64" not in text


def test_audio_extra_excludes_streamrip() -> None:
    with (REPO_ROOT / "pyproject.toml").open("rb") as handle:
        data = tomllib.load(handle)

    audio = data["project"]["optional-dependencies"]["audio"]
    assert audio == ["yt-dlp[default]"]


def test_env_example_uses_streamrip_config_not_credentials() -> None:
    text = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    assert "STREAMRIP_CONFIG=" in text
    for unsupported in (
        "TIDAL_USERNAME",
        "TIDAL_PASSWORD",
        "QOBUZ_EMAIL",
        "QOBUZ_PASSWORD",
        "DEEZER_ARL",
    ):
        assert unsupported not in text


def test_compose_declares_bot_and_local_bot_api() -> None:
    text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "bot:" in text
    assert "telegram-bot-api:" in text
    assert "image: aiogram/telegram-bot-api:latest" in text
    assert "tdlib/telegram-bot-api" not in text
    assert "TELEGRAM_LOCAL" in text
    assert "TELEGRAM_API_ID" in text
    assert "TELEGRAM_API_HASH" in text
    assert "restart: unless-stopped" in text
    assert "/healthz" in text
    assert "./STATE/telegram-bot-api:/var/lib/telegram-bot-api" in text
    assert "./STATE/telegram-bot-api:/var/lib/telegram-bot-api:ro" in text
    assert "group_add:" in text
    assert '"101"' in text


def test_runbook_documents_local_api_uid_and_local_logout() -> None:
    text = (REPO_ROOT / "docs" / "RUNBOOK.md").read_text(encoding="utf-8")

    assert "chown -R 101:101 STATE/telegram-bot-api" in text
    assert "telegram-bot-api:8081/bot${TG_BOT_TOKEN}/logOut" in text
    assert "STREAMRIP_CONFIG" in text
    assert "TIDAL_USERNAME" not in text
    assert "non-audio" in text.lower()


def test_public_api_override_disables_local_mode() -> None:
    text = (REPO_ROOT / "compose.public-api.yml").read_text(encoding="utf-8")

    assert "USE_LOCAL_BOT_API" in text
    assert "false" in text


def test_compose_config_when_docker_is_available(tmp_path: Path) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker is not installed")

    for name in ("docker-compose.yml", "compose.public-api.yml"):
        shutil.copy(REPO_ROOT / name, tmp_path / name)
    (tmp_path / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (tmp_path / ".env").write_text("", encoding="utf-8")

    result = subprocess.run(
        [docker, "compose", "config", "--quiet"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    overridden = subprocess.run(
        [
            docker,
            "compose",
            "-f",
            "docker-compose.yml",
            "-f",
            "compose.public-api.yml",
            "config",
            "--quiet",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert overridden.returncode == 0, overridden.stderr
