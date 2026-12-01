"""Telegram publication: photo card, audio reply, cleanup and owner DMs."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar
from uuid import uuid4

import httpx
from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import (
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichMessage,
    ReplyParameters,
)
from PIL import Image, ImageOps

from ..config import Settings
from ..models import MatchReview, Track
from .emoji import EmojiResolver
from .links import PlatformLinks, build_caption, fetch_platform_links, format_post_link

MAX_THUMBNAIL_BYTES = 200 * 1024
THUMBNAIL_SIZE = (320, 320)
THUMBNAIL_QUALITIES = (85, 80, 75, 70, 65, 60, 55, 50, 45, 40, 35)
SEND_MAX_ATTEMPTS = 5
SEND_RETRY_CAP_S = 60

logger = logging.getLogger(__name__)

_OWNER_EMOJI = (
    "⚠️",
    "❌",
    "✅",
    "ℹ️",
    "🎧",
    "🎵",
    "📊",
    "📦",
    "📶",
    "🏠",
    "❤️",
    "🔄",
    "➕",
    "🗑",
    "🔔",
    "📌",
    "🚫",
    "⚙",
)

PhotoSentHook = Callable[[int], Awaitable[None]]
AudioSentHook = Callable[[int], Awaitable[None]]

T = TypeVar("T")


async def _sleep(seconds: float) -> None:
    """Indirection so retry tests do not wait in real time."""
    await asyncio.sleep(seconds)


class SendError(RuntimeError):
    """A publication step failed; the caller must keep the raw post."""


@dataclass(frozen=True, slots=True)
class PostLink:
    photo_message_id: int
    audio_message_id: int
    url: str


def _safe_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-")
    return cleaned[:60] or "track"


def _remove_temp_file(path: Path | None) -> None:
    """Remove a temporary artifact; cleanup failures must never fail a post."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("cannot remove temporary file %s: %s", path, exc)


class TelegramSender:
    """Publishes a prepared card and audio file as one Telegram post."""

    def __init__(self, bot: Bot, http: httpx.AsyncClient, settings: Settings) -> None:
        self.bot = bot
        self.http = http
        self.settings = settings
        self.emoji: EmojiResolver | None = None
        self._chat_usernames: dict[int, str | None] = {}

    async def send_post(
        self,
        channel_id: int,
        card_path: Path,
        audio_path: Path,
        cover_path: Path | None,
        track: Track,
        raw_chat_id: int | None = None,
        raw_message_id: int | None = None,
        on_photo_sent: PhotoSentHook | None = None,
        on_audio_sent: AudioSentHook | None = None,
    ) -> PostLink:
        """Publish photo then audio; delete the raw post only after success."""
        links = await self._platform_links(track)
        caption = build_caption(
            track, links, has_spotify=track.spotify_url is not None
        )

        try:
            photo = await self._with_retry(
                lambda: self.bot.send_photo(
                    chat_id=channel_id,
                    photo=FSInputFile(card_path),
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                )
            )
        except Exception as exc:
            raise SendError(f"send_photo failed: {exc}") from exc

        if on_photo_sent is not None:
            try:
                await on_photo_sent(photo.message_id)
            except Exception as exc:
                await self._delete_photo_or_warn(channel_id, photo.message_id)
                raise SendError(f"on_photo_sent failed: {exc}") from exc

        thumbnail_path = self._make_thumbnail(cover_path, track.spotify_id)
        try:
            audio = await self._with_retry(
                lambda: self.bot.send_audio(
                    chat_id=channel_id,
                    audio=FSInputFile(audio_path),
                    performer=track.artist or None,
                    title=track.title or None,
                    duration=(
                        track.duration_ms // 1000
                        if track.duration_ms is not None
                        else None
                    ),
                    thumbnail=(
                        FSInputFile(thumbnail_path) if thumbnail_path else None
                    ),
                    reply_parameters=ReplyParameters(message_id=photo.message_id),
                )
            )
        except Exception as exc:
            await self._delete_photo_or_warn(channel_id, photo.message_id)
            raise SendError(f"send_audio failed: {exc}") from exc
        finally:
            _remove_temp_file(thumbnail_path)

        if on_audio_sent is not None:
            try:
                await on_audio_sent(audio.message_id)
            except Exception as exc:
                # The audio is live but the intent was not persisted. Remove
                # both visible messages before reporting the failure.
                await self._delete_partial_post(
                    channel_id, photo.message_id, audio.message_id
                )
                raise SendError(f"on_audio_sent failed: {exc}") from exc

        if raw_chat_id is not None and raw_message_id is not None:
            deleted = await self.delete_message(raw_chat_id, raw_message_id)
            if not deleted:
                await self.notify_owner(
                    "Пост опубликован, но исходное сообщение "
                    f"{raw_message_id} в чате {raw_chat_id} удалить не удалось."
                )

        url = await self.post_url(channel_id, photo.message_id)
        return PostLink(
            photo_message_id=photo.message_id,
            audio_message_id=audio.message_id,
            url=url,
        )

    async def _with_retry(self, action: Callable[[], Awaitable[T]]) -> T:
        """Retry Telegram 429/5xx/network failures with bounded backoff.

        ``retry_after`` is honored up to ``SEND_RETRY_CAP_S``. Other errors
        (bad request, forbidden, ...) are not retried.
        """
        for attempt in range(1, SEND_MAX_ATTEMPTS + 1):
            try:
                return await action()
            except TelegramRetryAfter as exc:
                if attempt == SEND_MAX_ATTEMPTS:
                    raise
                delay = min(max(float(exc.retry_after), 0.0), SEND_RETRY_CAP_S)
                logger.warning(
                    "Telegram send 429 (attempt %s/%s): %s; retrying in %.0fs",
                    attempt,
                    SEND_MAX_ATTEMPTS,
                    exc,
                    delay,
                )
            except (TelegramNetworkError, TelegramServerError) as exc:
                if attempt == SEND_MAX_ATTEMPTS:
                    raise
                delay = min(float(2 ** (attempt - 1)), SEND_RETRY_CAP_S)
                logger.warning(
                    "Telegram send failed (attempt %s/%s): %s; "
                    "retrying in %.0fs",
                    attempt,
                    SEND_MAX_ATTEMPTS,
                    exc,
                    delay,
                )
            await _sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _delete_partial_post(
        self, channel_id: int, photo_message_id: int, audio_message_id: int
    ) -> None:
        """Remove both messages of a post whose intent could not be saved."""
        if await self.delete_message(channel_id, audio_message_id):
            await self._delete_photo_or_warn(channel_id, photo_message_id)
            return
        await self.notify_owner(
            "Не удалось удалить аудио "
            f"{audio_message_id} в канале {channel_id}; "
            "удалите пост вручную."
        )

    async def delete_message(self, channel_id: int, message_id: int) -> bool:
        """Delete a message, treating an already-missing message as success.

        Returns ``True`` when the message is gone (deleted or absent) and
        ``False`` for any other failure. Never raises: a cleanup failure must
        not hide the original publication error.
        """
        try:
            await self.bot.delete_message(chat_id=channel_id, message_id=message_id)
        except Exception as exc:  # noqa: BLE001 - cleanup must never mask the post error
            text = str(exc).lower()
            if "message to delete not found" in text:
                logger.info(
                    "message %s in chat %s is already gone: %s",
                    message_id,
                    channel_id,
                    exc,
                )
                return True
            logger.warning(
                "failed to delete message %s in chat %s: %s",
                message_id,
                channel_id,
                exc,
            )
            return False
        return True

    async def _delete_photo_or_warn(
        self, channel_id: int, photo_message_id: int
    ) -> None:
        """Delete a partial post's photo; ask the owner to remove it if that fails."""
        if await self.delete_message(channel_id, photo_message_id):
            return
        await self.notify_owner(
            "Не удалось удалить фото "
            f"{photo_message_id} в канале {channel_id}; удалите его вручную."
        )

    async def post_url(self, channel_id: int, message_id: int) -> str:
        """Public or private link to ``message_id``, resolved once per channel.

        If ``get_chat`` fails, the private ``t.me/c/...`` form is returned as
        a best effort without caching the failure, so a later call can retry.
        """
        if channel_id not in self._chat_usernames:
            try:
                chat = await self.bot.get_chat(channel_id)
            except Exception as exc:  # noqa: BLE001 - a link must not fail a published post
                logger.warning("cannot resolve chat %s for a post link: %s", channel_id, exc)
                return format_post_link(channel_id, None, message_id)
            self._chat_usernames[channel_id] = getattr(chat, "username", None)
        return format_post_link(
            channel_id, self._chat_usernames[channel_id], message_id
        )

    async def notify_owner_review(self, track: Track, review: MatchReview) -> None:
        """Ask the owner to approve a borderline YouTube candidate."""
        if review.id is None:
            return
        duration = (
            f"{review.duration_s:.0f} c"
            if review.duration_s is not None
            else "duration unknown"
        )
        spotify_duration = (
            f"{track.duration_ms / 1000:.0f} c"
            if track.duration_ms is not None
            else "?"
        )
        score = f"{review.score:.1f}" if review.score is not None else "?"
        warning = self.emoji.html("⚠️") if self.emoji is not None else "⚠️"
        text = (
            f"{warning} <b>Спорное совпадение</b>\n"
            f"<b>Spotify:</b> {html.escape(track.artist, quote=False)} — "
            f"{html.escape(track.title, quote=False)}\n"
            f"<b>YouTube:</b> {html.escape(review.title, quote=False)}\n"
            f"<b>Канал:</b> {html.escape(review.channel or 'неизвестен', quote=False)}\n"
            f"<b>Длительность:</b> YouTube {duration} / Spotify {spotify_duration} · "
            f"score {score}\n\n"
            "Опубликовать этот вариант?"
        )
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Опубликовать",
                        callback_data=f"tf:review:{review.id}:approve",
                    ),
                    InlineKeyboardButton(
                        text="Пропустить",
                        callback_data=f"tf:review:{review.id}:reject",
                    ),
                ]
            ]
        )
        try:
            await self.bot.send_message(
                self.settings.tg_owner_id,
                text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        except Exception:
            logger.exception("failed to send review DM")
            raise

    def _premium_text(self, text: str) -> str:
        """Escape plain text and upgrade known emoji to custom emoji tags."""
        escaped = html.escape(text, quote=False)
        if self.emoji is None:
            return escaped
        for glyph in sorted(_OWNER_EMOJI, key=len, reverse=True):
            premium = self.emoji.html(glyph)
            if premium != glyph:
                escaped = escaped.replace(glyph, premium)
        return escaped

    async def notify_owner(self, text: str) -> None:
        """Send an owner DM; rich when premium emoji is available."""
        if self.emoji is None:
            try:
                await self.bot.send_message(self.settings.tg_owner_id, text)
            except Exception:
                logger.exception("failed to notify the owner")
            return

        rich = self._owner_rich(text)
        send_rich = getattr(self.bot, "send_rich_message", None)
        if send_rich is not None:
            try:
                await send_rich(
                    chat_id=self.settings.tg_owner_id,
                    rich_message=InputRichMessage(html=rich),
                )
                return
            except Exception as exc:  # noqa: BLE001 - fallback must still notify
                logger.info("rich owner notification rejected: %s", exc)
        try:
            await self.bot.send_message(
                self.settings.tg_owner_id,
                self._premium_text(text),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            logger.exception("failed to notify the owner")

    def _owner_rich(self, text: str) -> str:
        """Small, consistent rich message for errors, success and status DMs."""
        stripped = text.strip()
        icon = ""
        rest = stripped
        for candidate in _OWNER_EMOJI:
            if stripped.startswith(candidate):
                icon = self.emoji.html(candidate) if self.emoji is not None else candidate
                rest = stripped[len(candidate) :].lstrip(" :—-")
                break
        body = self._premium_text(rest).replace("\n", "<br/>")
        if icon:
            return f"<p>{icon} <b>{body}</b></p>"
        return f"<p><b>{body}</b></p>"

    async def _platform_links(self, track: Track) -> PlatformLinks:
        if not track.spotify_url:
            return PlatformLinks(spotify=None, apple_music=None, youtube_music=None)
        if not self.settings.odesli_enabled:
            return PlatformLinks(
                spotify=track.spotify_url,
                apple_music=None,
                youtube_music=None,
            )
        return await fetch_platform_links(track.spotify_url, self.http)

    def _make_thumbnail(self, cover_path: Path | None, spotify_id: str) -> Path | None:
        """Render a 320x320 JPEG under 200 KB; ``None`` when no cover exists."""
        if cover_path is None:
            return None
        try:
            thumbnail_dir = self.settings.state_dir / "tmp"
            thumbnail_dir.mkdir(parents=True, exist_ok=True)
            target = thumbnail_dir / f"thumb-{_safe_name(spotify_id)}-{uuid4().hex[:8]}.jpg"

            with Image.open(cover_path) as source:
                image = ImageOps.exif_transpose(source).convert("RGBA")
                background = Image.new("RGB", image.size, (255, 255, 255))
                background.paste(image, mask=image.getchannel("A"))
                thumbnail = ImageOps.fit(
                    background,
                    THUMBNAIL_SIZE,
                    method=Image.Resampling.LANCZOS,
                )
                for quality in THUMBNAIL_QUALITIES:
                    thumbnail.save(target, format="JPEG", quality=quality, optimize=True)
                    if target.stat().st_size < MAX_THUMBNAIL_BYTES:
                        return target
            return target
        except Exception as exc:  # noqa: BLE001 - any Pillow failure means no thumbnail
            logger.warning("cannot render thumbnail from %s: %s", cover_path, exc)
            return None
