"""Telegram dispatcher and the process-level bot wiring."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ChatMemberStatus
from aiogram.types import Message, Update
from aiohttp import web

from ..audio.providers import AudioProvider, build_providers
from ..audio.providers.base import AUDIO_EXTENSIONS
from ..audio.service import AudioAcquirer
from ..card.render import render_card
from ..config import Settings
from ..control.service import CollectionService
from ..db import Database
from ..logging import setup_logging
from ..models import Track
from ..pause import PauseGate
from ..publish import PublishService
from ..queue import JobQueue
from ..scheduler import Scheduler
from ..spotify.auth import SpotifyAuth
from ..spotify.client import SpotifyClient
from ..spotify.poll import SpotifyPoller
from .control import ControlHandlers, register_control_handlers
from .control_panel import PanelRenderer
from .download import TelegramFileDownloader
from .emoji import EmojiResolver
from .health import HealthState, create_health_app
from .links import CAPTION_MARKER, fetch_platform_links
from .manual import IngestRequest, ManualIngest, extract_spotify_track_id
from .sender import TelegramSender

logger = logging.getLogger(__name__)

HEALTH_HOST = "0.0.0.0"
HEALTH_PORT = 8080
HTTP_TIMEOUT_S = 30.0
BOT_API_TIMEOUT_S = 300.0

UrlLookup = Callable[[Track], Awaitable[list[str]]]


def build_urls_for_track(
    http: httpx.AsyncClient, *, odesli_enabled: bool = True
) -> UrlLookup:
    """Resolve Tidal/Qobuz/Deezer URLs for the streamrip provider.

    Odesli is the only source of these links: when it is disabled, the track
    has no Spotify URL, or a platform is absent, the provider gets no URL.
    """

    async def urls_for_track(track: Track) -> list[str]:
        if not odesli_enabled or not track.spotify_url:
            return []
        links = await fetch_platform_links(track.spotify_url, http)
        return [
            url
            for url in (links.tidal, links.qobuz, links.deezer)
            if url
        ]

    return urls_for_track


def build_provider_chain(
    settings: Settings,
    db: Database,
    http: httpx.AsyncClient,
) -> list[AudioProvider]:
    """Build the audio provider chain in ``AUDIO_PROVIDER_ORDER`` order."""
    return build_providers(
        db,
        settings,
        settings.state_dir / "tmp",
        build_urls_for_track(http, odesli_enabled=settings.odesli_enabled),
    )


def build_bot(settings: Settings) -> Bot:
    """Create the aiogram bot pointed at the local or public Bot API."""
    token = settings.tg_bot_token.get_secret_value()
    if settings.use_local_bot_api:
        session = AiohttpSession(
            api=TelegramAPIServer.from_base(settings.local_bot_api_url),
            timeout=BOT_API_TIMEOUT_S,
        )
    else:
        session = AiohttpSession(timeout=BOT_API_TIMEOUT_S)
    return Bot(token=token, session=session)


def _is_own_post(message: Message, bot_id: int) -> bool:
    if message.via_bot is not None and message.via_bot.id == bot_id:
        return True
    if message.from_user is not None and message.from_user.id == bot_id:
        return True
    return CAPTION_MARKER in (message.caption or "") or CAPTION_MARKER in (
        message.text or ""
    )


def _is_audio_document(message: Message) -> bool:
    document = message.document
    if document is None:
        return False
    mime_type = (document.mime_type or "").lower()
    if mime_type.startswith("audio/"):
        return True
    return Path(document.file_name or "").suffix.lower() in AUDIO_EXTENSIONS


def _build_ingest_request(
    message: Message, update_id: int | None
) -> IngestRequest | None:
    text = message.text or message.caption
    audio = message.audio
    document = message.document if _is_audio_document(message) else None

    if audio is None and document is None:
        if extract_spotify_track_id(text) is None:
            return None
        return IngestRequest(
            channel_id=message.chat.id,
            message_id=message.message_id,
            update_id=update_id,
            text=text,
        )

    if audio is not None:
        file_id = audio.file_id
        file_unique_id = audio.file_unique_id
        mime_type = audio.mime_type
        file_name = audio.file_name
    else:
        assert document is not None
        file_id = document.file_id
        file_unique_id = document.file_unique_id
        mime_type = document.mime_type
        file_name = document.file_name

    return IngestRequest(
        channel_id=message.chat.id,
        message_id=message.message_id,
        update_id=update_id,
        text=text,
        audio_file_id=file_id if audio is not None else None,
        document_file_id=file_id if document is not None else None,
        file_unique_id=file_unique_id,
        mime_type=mime_type,
        file_name=file_name,
    )


def create_dispatcher(
    settings: Settings,
    manual: ManualIngest,
    on_queued: Callable[[], Awaitable[object]] | None = None,
) -> Dispatcher:
    """Register the ``channel_post`` handler for the active channel."""
    dispatcher = Dispatcher()
    active_channel_id = settings.active_channel_id

    @dispatcher.channel_post()
    async def on_channel_post(
        message: Message, bot: Bot, event_update: Update
    ) -> None:
        if message.chat.id != active_channel_id:
            logger.debug(
                "ignoring channel post from %s (active channel is %s)",
                message.chat.id,
                active_channel_id,
            )
            return
        if _is_own_post(message, bot.id):
            logger.debug(
                "ignoring own post %s in %s",
                message.message_id,
                message.chat.id,
            )
            return

        request = _build_ingest_request(message, event_update.update_id)
        if request is None:
            logger.debug(
                "ignoring channel post %s without audio or a Spotify link",
                message.message_id,
            )
            return

        outcome = await manual.handle(request)
        logger.info(
            "manual drop %s:%s -> %s%s",
            message.chat.id,
            message.message_id,
            outcome.status,
            f" ({outcome.message})" if outcome.message else "",
        )
        if outcome.status == "queued" and on_queued is not None:
            # Do not make the Telegram update wait for a full download/card;
            # wake the publisher immediately instead of the next 60s tick.
            asyncio.ensure_future(on_queued())

    return dispatcher


async def check_channel_access(
    bot: Bot, channel_id: int, bot_id: int
) -> str | None:
    """Return why the bot cannot publish, or ``None`` when it can."""
    try:
        member = await bot.get_chat_member(chat_id=channel_id, user_id=bot_id)
    except Exception as exc:  # noqa: BLE001 - startup diagnostics must not crash
        return f"getChatMember failed: {exc}"

    status = member.status
    if status == ChatMemberStatus.CREATOR:
        return None
    if status != ChatMemberStatus.ADMINISTRATOR:
        status_value = getattr(status, "value", status)
        return f"bot is {status_value}, not an administrator"

    missing: list[str] = []
    if getattr(member, "can_post_messages", None) is False:
        missing.append("can_post_messages")
    if getattr(member, "can_delete_messages", None) is False:
        missing.append("can_delete_messages")
    if missing:
        return "missing rights: " + ", ".join(missing)
    return None


async def _startup_checks(
    bot: Bot, settings: Settings, sender: TelegramSender
) -> None:
    try:
        me = await bot.get_me()
    except Exception as exc:
        logger.exception("getMe failed")
        await sender.notify_owner(f"⚠️ Не удалось вызвать getMe: {exc}")
        return

    logger.info(
        "starting as @%s (id=%s), active channel %s",
        me.username,
        me.id,
        settings.active_channel_id,
    )
    problem = await check_channel_access(
        bot, settings.active_channel_id, me.id
    )
    if problem is None:
        return
    logger.error("startup channel check failed: %s", problem)
    await sender.notify_owner(
        f"⚠️ Канал {settings.active_channel_id}: {problem}. "
        "Добавь бота админом с правами публикации и удаления."
    )


async def start_health_server(
    health: HealthState,
    *,
    host: str = HEALTH_HOST,
    port: int = HEALTH_PORT,
) -> web.AppRunner:
    """Serve ``/healthz`` on the container network."""
    runner = web.AppRunner(create_health_app(health), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    logger.info("health server listening on %s:%s/healthz", host, port)
    return runner


async def _drop_webhook(bot: Bot) -> None:
    """Long polling and a leftover webhook cannot coexist."""
    try:
        await bot.delete_webhook(drop_pending_updates=False)
    except Exception:
        logger.warning(
            "deleteWebhook failed; polling may conflict with a webhook",
            exc_info=True,
        )


def run_bot(settings: Settings) -> None:
    """Blocking entry point used by ``bot run`` and the container."""
    asyncio.run(_run_bot(settings))


@dataclass(slots=True)
class BotRuntime:
    """Services shared by the polling loop and the scheduler."""

    bot: Bot
    http: httpx.AsyncClient
    db: Database
    sender: TelegramSender
    queue: JobQueue
    publish: PublishService
    poller: SpotifyPoller
    scheduler: Scheduler
    health: HealthState
    manual: ManualIngest
    control: CollectionService
    control_handlers: ControlHandlers
    emoji: EmojiResolver
    dispatcher: Dispatcher


def build_runtime(
    settings: Settings,
    db: Database,
    http: httpx.AsyncClient,
    bot: Bot,
    sender: TelegramSender,
) -> BotRuntime:
    """Construct every service the running bot needs."""
    auth = SpotifyAuth(db, settings, http)
    client = SpotifyClient(http, auth.ensure_token)
    poller = SpotifyPoller(db, client, settings)
    acquirer = AudioAcquirer(
        db,
        build_provider_chain(settings, db, http),
        settings.inbox_dir,
    )
    queue = JobQueue(db)
    pause_gate = PauseGate(db)
    publish = PublishService(
        db,
        acquirer,
        render_card,
        sender,
        settings,
        http,
        queue,
        pause_gate=pause_gate,
    )
    health = HealthState()
    scheduler = Scheduler(
        db, queue, publish, poller, settings, health, pause_gate=pause_gate
    )
    downloader = TelegramFileDownloader(bot, settings)
    manual = ManualIngest(db, settings, client, downloader, queue, sender)
    control = CollectionService(
        db, settings, client, poller, pause_gate=pause_gate
    )
    emoji = EmojiResolver(bot)
    sender.emoji = emoji
    renderer = PanelRenderer(emoji, settings)
    dispatcher = create_dispatcher(settings, manual, on_queued=scheduler.publish_manual)
    control_handlers = register_control_handlers(
        dispatcher, control, settings, renderer, emoji
    )
    return BotRuntime(
        bot=bot,
        http=http,
        db=db,
        sender=sender,
        queue=queue,
        publish=publish,
        poller=poller,
        scheduler=scheduler,
        health=health,
        manual=manual,
        control=control,
        control_handlers=control_handlers,
        emoji=emoji,
        dispatcher=dispatcher,
    )


async def _run_bot(settings: Settings) -> None:
    setup_logging(settings.log_level)
    settings.inbox_dir.mkdir(parents=True, exist_ok=True)
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    (settings.state_dir / "tmp").mkdir(parents=True, exist_ok=True)
    if not settings.fonts_dir.is_dir():
        logger.warning("FONTS_DIR %s does not exist", settings.fonts_dir)

    db = Database(settings.db_path)
    http = httpx.AsyncClient(
        timeout=HTTP_TIMEOUT_S, follow_redirects=True
    )
    bot = build_bot(settings)
    sender = TelegramSender(bot, http, settings)
    runtime: BotRuntime | None = None
    health_runner: web.AppRunner | None = None

    try:
        await db.connect()
        await db.migrate()

        runtime = build_runtime(settings, db, http, bot, sender)
        scheduler = runtime.scheduler

        await runtime.control.bootstrap()
        await runtime.emoji.load()
        await _startup_checks(bot, settings, sender)
        # Recover crash state (processing jobs, orphan photos, stale ingests)
        # explicitly before the first poll/publish; the APScheduler one-shot is
        # only a backstop, not the ordering guarantee.
        await scheduler.startup_recovery()
        scheduler.start()
        # Start /healthz before the first poll: a large Spotify library can make
        # that poll slow, and the compose healthcheck must see a live process.
        health_runner = await start_health_server(runtime.health)
        await scheduler.poll_tick()
        if runtime.health.last_error is not None:
            await sender.notify_owner(
                f"⚠️ Первый poll Spotify не удался: "
                f"{runtime.health.last_error}"
            )

        await _drop_webhook(bot)
        logger.info(
            "bot is polling; active channel %s, local Bot API %s",
            settings.active_channel_id,
            settings.use_local_bot_api,
        )
        await runtime.dispatcher.start_polling(bot)
    except Exception as exc:
        logger.exception("bot stopped with an error")
        await sender.notify_owner(f"❌ Бот остановился: {exc}")
        raise
    finally:
        if runtime is not None:
            runtime.scheduler.shutdown()
        if health_runner is not None:
            await health_runner.cleanup()
        await bot.session.close()
        await http.aclose()
        await db.close()
        logger.info("bot stopped")
