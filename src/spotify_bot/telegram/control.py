"""Owner-only DM control panel handlers and rich-message fallback."""

from __future__ import annotations

import html as html_lib
import logging
import re

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichMessage,
    Message,
)

from ..config import Settings
from ..control.contracts import ControlService, DashboardData, SyncSummary
from .control_panel import PanelAction, PanelRenderer, dashboard_action_rows
from .emoji import EmojiResolver

logger = logging.getLogger(__name__)

ACTION_PREFIX = "tf:"
FALLBACK_LIMIT = 4000

_PLAYLIST_URL_RE = re.compile(
    r"(?:https?://)?open\.spotify\.com/"
    r"(?:intl-[A-Za-z-]+/)?playlist/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
_PLAYLIST_URI_RE = re.compile(r"spotify:playlist:([A-Za-z0-9_-]+)", re.IGNORECASE)

_TABLE_CELL_END_RE = re.compile(r"</t[dh]\s*>", re.IGNORECASE)
_PREMIUM_EMOJI_RE = re.compile(
    r"<tg-emoji\b[^>]*>(.*?)</tg-emoji\s*>",
    re.IGNORECASE | re.DOTALL,
)
_BLOCK_END_RE = re.compile(
    r"</(?:p|h[1-6]|tr|li|blockquote|footer|table|ul|ol)\s*>"
    r"|<br\s*/?>|<hr\s*/?>",
    re.IGNORECASE,
)


def extract_playlist_link(text: str | None) -> str | None:
    """Return a canonical Spotify playlist URL/URI found in ``text``."""
    if not text:
        return None
    match = _PLAYLIST_URI_RE.search(text)
    if match is not None:
        return f"spotify:playlist:{match.group(1)}"
    match = _PLAYLIST_URL_RE.search(text)
    if match is not None:
        return f"https://open.spotify.com/playlist/{match.group(1)}"
    return None


def rich_to_plain(text: str) -> str:
    """Approximate rich HTML as plain text for the old-API fallback."""
    plain = re.sub(
        r"<tg-button\b[^>]*>.*?</tg-button\s*>",
        "",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    plain = re.sub(r"</?tg-button-row\b[^>]*>", "", plain, flags=re.IGNORECASE)
    plain = _PREMIUM_EMOJI_RE.sub(r"\1", plain)
    plain = _TABLE_CELL_END_RE.sub(" | ", plain)
    plain = _BLOCK_END_RE.sub("\n", plain)
    plain = re.sub(r"<li\b[^>]*>", "• ", plain, flags=re.IGNORECASE)
    plain = re.sub(r"<[^>]+>", "", plain)
    plain = html_lib.unescape(plain)
    plain = re.sub(r"[ \t]+", " ", plain)
    plain = re.sub(r" *\n *", "\n", plain)
    plain = re.sub(r"\n{3,}", "\n\n", plain).strip()
    if len(plain) > FALLBACK_LIMIT:
        plain = plain[: FALLBACK_LIMIT - 1].rstrip() + "…"
    return plain


def strip_premium_emoji(text: str) -> str:
    """Keep the glyphs but drop ``<tg-emoji>`` tags for an older Bot API."""
    return _PREMIUM_EMOJI_RE.sub(r"\1", text)


def _keyboard_label(action: PanelAction) -> str:
    glyph = action.fallback_glyph or action.glyph
    label = f"{glyph} {action.label}" if glyph else action.label
    encoded = label.encode("utf-8")
    if len(encoded) <= 60:
        return label
    kept: list[str] = []
    used = 0
    for char in label:
        size = len(char.encode("utf-8"))
        if used + size > 57:
            break
        kept.append(char)
        used += size
    return "".join(kept).rstrip() + "…"


def main_keyboard(data: DashboardData) -> InlineKeyboardMarkup:
    """Inline keyboard mirroring every dashboard action, including playlists."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=_keyboard_label(action),
                    callback_data=action.callback_data,
                )
                for action in row
            ]
            for row in dashboard_action_rows(data)
        ]
    )


def _home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🏠 Панель", callback_data="tf:home")]
        ]
    )


def _coverage_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="↻ Проверить", callback_data="tf:sync"),
                InlineKeyboardButton(text="🏠 Панель", callback_data="tf:home"),
            ]
        ]
    )


def _sync_notice(summary: SyncSummary) -> str:
    parts: list[str] = []
    if summary.added:
        parts.append(f"добавлено {summary.added}")
    if summary.updated:
        parts.append(f"обновлено {summary.updated}")
    if summary.enqueued:
        parts.append(f"в очередь {summary.enqueued}")
    if summary.cancelled:
        parts.append(f"отменено {summary.cancelled}")
    if summary.errors:
        error_text = "; ".join(summary.errors)
        if len(error_text) > 350:
            error_text = error_text[:349].rstrip() + "…"
        parts.append(f"не удалось: {error_text}")
    if not parts:
        return "Проверка завершена: изменений нет."
    return "Проверка: " + ", ".join(parts) + "."


def _error_text(exc: Exception) -> str:
    return str(exc).strip() or exc.__class__.__name__


class ControlHandlers:
    """Owner DM handlers; all state comes from the ``ControlService``."""

    def __init__(
        self,
        control: ControlService,
        settings: Settings,
        renderer: PanelRenderer,
        emoji: EmojiResolver,
    ) -> None:
        self.control = control
        self.settings = settings
        self.renderer = renderer
        self.emoji = emoji
        self._panels: dict[int, int] = {}

    @property
    def channel_id(self) -> int:
        return self.settings.active_channel_id

    def _is_owner_message(self, message: Message) -> bool:
        user = message.from_user
        return (
            message.chat.type == ChatType.PRIVATE
            and user is not None
            and user.id == self.settings.tg_owner_id
        )

    def _is_owner_callback(self, query: CallbackQuery) -> bool:
        message = query.message
        return (
            message is not None
            and message.chat.type == ChatType.PRIVATE
            and query.from_user.id == self.settings.tg_owner_id
        )

    async def on_start(self, message: Message, bot: Bot) -> None:
        await self._command_dashboard(message, bot)

    async def on_panel(self, message: Message, bot: Bot) -> None:
        await self._command_dashboard(message, bot)

    async def on_help(self, message: Message, bot: Bot) -> None:
        await self._command_dashboard(message, bot)

    async def _command_dashboard(self, message: Message, bot: Bot) -> None:
        if not self._is_owner_message(message):
            return
        chat_id = message.chat.id
        try:
            await self._show_dashboard(bot, chat_id)
        except Exception as exc:
            logger.exception("cannot render control dashboard")
            await self._show_error(
                bot,
                chat_id,
                f"Не удалось открыть панель: {_error_text(exc)}",
            )

    async def on_text(self, message: Message, bot: Bot) -> None:
        """Any owner playlist link in the DM adds and syncs that playlist."""
        if not self._is_owner_message(message):
            return
        text = (message.text or "").strip()
        if not text or text.startswith("/"):
            return
        chat_id = message.chat.id
        link = extract_playlist_link(text)
        if link is None:
            await self._show_error(
                bot,
                chat_id,
                "Не удалось найти ссылку на плейлист Spotify. "
                "Пришли ссылку вида https://open.spotify.com/playlist/…",
            )
            return

        try:
            collection = await self.control.add_playlist(link, self.channel_id)
        except Exception as exc:
            logger.exception("cannot add playlist from %s", link)
            await self._show_error(
                bot,
                chat_id,
                f"Не удалось добавить плейлист: {_error_text(exc)}",
            )
            return

        try:
            summary = await self.control.sync(self.channel_id)
        except Exception as exc:
            logger.exception("playlist %s added, but sync failed", collection.id)
            notice = (
                f"Плейлист «{collection.name}» сохранён, но первая "
                f"синхронизация не удалась: {_error_text(exc)}. "
                "Догрузка повторится при следующей проверке."
            )
        else:
            notice = (
                f"Плейлист «{collection.name}» добавлен. {_sync_notice(summary)}"
            )
        await self._show_dashboard(bot, chat_id, notice=notice)

    async def on_callback(self, query: CallbackQuery, bot: Bot) -> None:
        if not self._is_owner_callback(query) or query.message is None:
            return
        chat_id = query.message.chat.id
        previous = query.message.message_id
        data = query.data or ""
        await self._answer(bot, query)

        try:
            await self._dispatch_callback(bot, chat_id, data, previous)
        except Exception as exc:
            logger.exception("control callback %s failed", data)
            await self._show_error(
                bot,
                chat_id,
                f"Не удалось выполнить действие: {_error_text(exc)}",
                previous=previous,
            )

    async def _dispatch_callback(
        self,
        bot: Bot,
        chat_id: int,
        data: str,
        previous: int,
    ) -> None:
        if data == "tf:add":
            await self._show_add_prompt(bot, chat_id, previous=previous)
            return
        if data == "tf:home":
            await self._show_dashboard(bot, chat_id, previous=previous)
            return
        if data == "tf:likes":
            await self._toggle_liked(bot, chat_id, previous)
            return
        if data == "tf:sync":
            summary = await self.control.sync(self.channel_id)
            await self._show_dashboard(
                bot,
                chat_id,
                notice=_sync_notice(summary),
                previous=previous,
            )
            return
        if data == "tf:coverage":
            await self._show_coverage(bot, chat_id, previous=previous)
            return
        if data == "tf:settings":
            await self._show_settings(bot, chat_id, previous=previous)
            return
        if data == "tf:pause":
            await self.control.set_paused(True)
            await self._show_dashboard(
                bot,
                chat_id,
                notice="Публикация приостановлена.",
                previous=previous,
            )
            return
        if data == "tf:resume":
            await self.control.set_paused(False)
            await self._show_dashboard(
                bot,
                chat_id,
                notice="Публикация возобновлена.",
                previous=previous,
            )
            return
        if data.startswith("tf:review:"):
            await self._review_action(bot, chat_id, data, previous)
            return
        if data.startswith("tf:pl:"):
            await self._collection_action(bot, chat_id, data, previous)
            return
        await self._show_dashboard(
            bot,
            chat_id,
            notice="Неизвестное действие.",
            previous=previous,
        )

    async def _toggle_liked(
        self, bot: Bot, chat_id: int, previous: int
    ) -> None:
        data = await self.control.dashboard(self.channel_id)
        liked = next(
            (
                collection
                for collection in data.collections
                if collection.kind == "liked" or collection.id == "liked"
            ),
            None,
        )
        enabled = liked.enabled if liked is not None else False
        result = await self.control.toggle_liked(not enabled)
        state = "включено" if result.enabled else "выключено"
        await self._show_dashboard(
            bot,
            chat_id,
            notice=f"Избранное {state}.",
            previous=previous,
        )

    async def _review_action(
        self,
        bot: Bot,
        chat_id: int,
        data: str,
        previous: int,
    ) -> None:
        parts = data.split(":")
        if len(parts) != 4 or not parts[2].isdigit():
            raise ValueError("Некорректная кнопка проверки кандидата")
        review_id = int(parts[2])
        action = parts[3]
        if action == "approve":
            approved = await self.control.approve_review(review_id)
            notice = (
                "Кандидат одобрен, ставлю в очередь."
                if approved
                else "Кандидат уже обработан."
            )
        elif action == "reject":
            rejected = await self.control.reject_review(review_id)
            notice = (
                "Кандидат пропущен."
                if rejected
                else "Кандидат уже обработан."
            )
        else:
            raise ValueError("Неизвестное действие проверки кандидата")
        await self._show_dashboard(bot, chat_id, notice=notice, previous=previous)

    async def _collection_action(
        self,
        bot: Bot,
        chat_id: int,
        data: str,
        previous: int,
    ) -> None:
        parts = data.split(":")
        if len(parts) != 4 or not parts[2]:
            raise ValueError("Некорректная кнопка источника")
        _, _, collection_id, action = parts
        dashboard = await self.control.dashboard(self.channel_id)
        collection = next(
            (item for item in dashboard.collections if item.id == collection_id),
            None,
        )
        if collection is None:
            raise ValueError("Источник не найден")

        if action == "toggle":
            result = await self.control.toggle_collection(
                collection_id, not collection.enabled
            )
            state = "включён" if result.enabled else "выключен"
            notice = f"Плейлист «{result.name}» {state}."
        elif action == "remove":
            await self.control.remove_collection(collection_id)
            notice = f"Плейлист «{collection.name}» удалён."
        else:
            raise ValueError("Неизвестное действие с источником")

        await self._show_dashboard(bot, chat_id, notice=notice, previous=previous)

    async def _show_dashboard(
        self,
        bot: Bot,
        chat_id: int,
        *,
        notice: str | None = None,
        previous: int | None = None,
    ) -> None:
        data: DashboardData = await self.control.dashboard(self.channel_id)
        html = self.renderer.dashboard(data, notice=notice)
        await self._replace_panel(
            bot,
            chat_id,
            html,
            main_keyboard(data),
            previous=previous,
        )

    async def _show_settings(
        self, bot: Bot, chat_id: int, *, previous: int | None = None
    ) -> None:
        data = await self.control.dashboard(self.channel_id)
        html = self.renderer.settings_panel(data)
        await self._replace_panel(
            bot, chat_id, html, _home_keyboard(), previous=previous
        )

    async def _show_coverage(
        self, bot: Bot, chat_id: int, *, previous: int | None = None
    ) -> None:
        coverage = await self.control.coverage(self.channel_id)
        html = self.renderer.coverage_panel(coverage)
        await self._replace_panel(
            bot, chat_id, html, _coverage_keyboard(), previous=previous
        )

    async def _show_add_prompt(
        self, bot: Bot, chat_id: int, *, previous: int | None = None
    ) -> None:
        await self._replace_panel(
            bot,
            chat_id,
            self.renderer.add_prompt(),
            _home_keyboard(),
            previous=previous,
        )

    async def _show_error(
        self,
        bot: Bot,
        chat_id: int,
        message: str,
        *,
        previous: int | None = None,
    ) -> None:
        await self._replace_panel(
            bot,
            chat_id,
            self.renderer.error_panel(message),
            _home_keyboard(),
            previous=previous,
        )

    async def _replace_panel(
        self,
        bot: Bot,
        chat_id: int,
        html: str,
        keyboard: InlineKeyboardMarkup,
        *,
        previous: int | None = None,
    ) -> None:
        old_message_id = previous if previous is not None else self._panels.get(chat_id)
        new_message_id = await self._send_panel(bot, chat_id, html, keyboard)
        self._panels[chat_id] = new_message_id
        if old_message_id is not None and old_message_id != new_message_id:
            await self._delete_message(bot, chat_id, old_message_id)

    async def _send_panel(
        self,
        bot: Bot,
        chat_id: int,
        html: str,
        keyboard: InlineKeyboardMarkup,
    ) -> int:
        try:
            sent = await bot.send_rich_message(
                chat_id=chat_id,
                rich_message=InputRichMessage(html=html),
            )
        except TelegramAPIError as exc:
            logger.info("rich message rejected (%s); retrying without emoji", exc)
            plain_html = strip_premium_emoji(html)
            if isinstance(exc, TelegramBadRequest) and plain_html != html:
                try:
                    sent = await bot.send_rich_message(
                        chat_id=chat_id,
                        rich_message=InputRichMessage(html=plain_html),
                    )
                    return sent.message_id
                except TelegramAPIError as retry_exc:
                    logger.info(
                        "rich message rejected without emoji (%s); using text",
                        retry_exc,
                    )
            sent = await bot.send_message(
                chat_id=chat_id,
                text=rich_to_plain(html),
                reply_markup=keyboard,
            )
        return sent.message_id

    async def _answer(self, bot: Bot, query: CallbackQuery) -> None:
        try:
            await bot.answer_callback_query(query.id)
        except Exception as exc:  # noqa: BLE001 - answering is best-effort
            logger.debug("cannot answer callback %s: %s", query.id, exc)

    async def _delete_message(self, bot: Bot, chat_id: int, message_id: int) -> None:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception as exc:  # noqa: BLE001 - the old panel may already be gone
            logger.debug("cannot delete panel %s:%s: %s", chat_id, message_id, exc)


def register_control_handlers(
    dispatcher: Dispatcher,
    control: ControlService,
    settings: Settings,
    renderer: PanelRenderer,
    emoji: EmojiResolver,
) -> ControlHandlers:
    """Attach the owner DM panel to an existing dispatcher."""
    handlers = ControlHandlers(control, settings, renderer, emoji)
    dispatcher.message(Command("start"))(handlers.on_start)
    dispatcher.message(Command("panel"))(handlers.on_panel)
    dispatcher.message(Command("help"))(handlers.on_help)
    dispatcher.message(F.text, ~F.text.startswith("/"))(handlers.on_text)
    dispatcher.callback_query(F.data.startswith(ACTION_PREFIX))(handlers.on_callback)
    return handlers
