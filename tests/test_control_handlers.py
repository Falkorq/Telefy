"""Owner DM control handlers: commands, links, callbacks and fallback."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from aiogram import Dispatcher
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    InputRichMessage,
    Message,
    Update,
    User,
)

from spotify_bot.config import Settings
from spotify_bot.control.contracts import (
    Collection,
    CoverageSummary,
    DashboardData,
    PlaylistError,
    SyncSummary,
)
from spotify_bot.telegram.control import (
    ControlHandlers,
    _sync_notice,
    extract_playlist_link,
    register_control_handlers,
    rich_to_plain,
)
from spotify_bot.telegram.control_panel import PanelRenderer
from spotify_bot.telegram.emoji import EmojiResolver

OWNER_ID = 1
CHAT_ID = 500
CHANNEL_ID = 200


class PlainEmoji:
    def html(self, glyph: str, fallback: str | None = None) -> str:
        return fallback if fallback is not None else glyph


class PremiumEmoji:
    def html(self, glyph: str, fallback: str | None = None) -> str:
        return f'<tg-emoji emoji-id="42">{glyph}</tg-emoji>'


class FakeBot:
    """Record every call the handlers make."""

    def __init__(self) -> None:
        self.id = 999
        self.rich: list[tuple[int, InputRichMessage]] = []
        self.messages: list[dict[str, Any]] = []
        self.deleted: list[tuple[int, int]] = []
        self.answers: list[tuple[str, str | None]] = []
        self.reject_rich = False
        self.rich_rejections_remaining = 0
        self._next_message_id = 100

    def _message_id(self) -> int:
        self._next_message_id += 1
        return self._next_message_id

    async def send_rich_message(
        self, chat_id: int, rich_message: InputRichMessage
    ) -> SimpleNamespace:
        self.rich.append((chat_id, rich_message))
        if self.rich_rejections_remaining > 0:
            self.rich_rejections_remaining -= 1
            raise TelegramBadRequest(
                method=cast(Any, SimpleNamespace()),
                message="custom emoji not supported",
            )
        if self.reject_rich:
            raise TelegramBadRequest(
                method=cast(Any, SimpleNamespace()),
                message="method not found",
            )
        return SimpleNamespace(message_id=self._message_id())

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> SimpleNamespace:
        self.messages.append(
            {"chat_id": chat_id, "text": text, "reply_markup": reply_markup}
        )
        return SimpleNamespace(message_id=self._message_id())

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        self.deleted.append((chat_id, message_id))
        return True

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None
    ) -> bool:
        self.answers.append((callback_query_id, text))
        return True


class FakeControlService:
    def __init__(self) -> None:
        self.collections: list[Collection] = [
            Collection(
                id="liked",
                kind="liked",
                name="Избранное",
                track_count=5,
            ),
            Collection(
                id="pl-1",
                kind="playlist",
                name="Road Trip",
                track_count=12,
            ),
        ]
        self.paused = False
        self.prod_enabled = False
        self.posted = 3
        self.total_tracks = 17
        self.sync_summary = SyncSummary(added=2, enqueued=2)
        self.coverage_data = CoverageSummary(
            percent=42.5,
            total=40,
            covered=17,
            posted=12,
            missing=(("Song 1", "Artist 1"),),
        )
        self.add_error: Exception | None = None
        self.calls: list[tuple[Any, ...]] = []

    async def dashboard(self, channel_id: int) -> DashboardData:
        self.calls.append(("dashboard", channel_id))
        return DashboardData(
            collections=tuple(self.collections),
            active_channel_id=channel_id,
            prod_enabled=self.prod_enabled,
            paused=self.paused,
            posted=self.posted,
            total_tracks=self.total_tracks,
        )

    async def add_playlist(self, url: str, channel_id: int) -> Collection:
        self.calls.append(("add_playlist", url, channel_id))
        if self.add_error is not None:
            raise self.add_error
        collection = Collection(
            id="new-playlist",
            kind="playlist",
            name="Fresh Finds",
            track_count=3,
            backfill_pending=True,
        )
        self.collections.append(collection)
        return collection

    async def toggle_collection(
        self, collection_id: str, enabled: bool
    ) -> Collection:
        self.calls.append(("toggle_collection", collection_id, enabled))
        index = self._index(collection_id)
        updated = replace(
            self.collections[index],
            enabled=enabled,
            backfill_pending=enabled,
        )
        self.collections[index] = updated
        return updated

    async def remove_collection(self, collection_id: str) -> None:
        self.calls.append(("remove_collection", collection_id))
        del self.collections[self._index(collection_id)]

    async def toggle_liked(self, enabled: bool) -> Collection:
        self.calls.append(("toggle_liked", enabled))
        index = self._index("liked")
        updated = replace(
            self.collections[index],
            enabled=enabled,
            backfill_pending=enabled,
        )
        self.collections[index] = updated
        return updated

    async def sync(self, channel_id: int) -> SyncSummary:
        self.calls.append(("sync", channel_id))
        return self.sync_summary

    async def coverage(self, channel_id: int) -> CoverageSummary:
        self.calls.append(("coverage", channel_id))
        return self.coverage_data

    async def set_paused(self, paused: bool) -> None:
        self.calls.append(("set_paused", paused))
        self.paused = paused

    async def approve_review(self, review_id: int) -> bool:
        self.calls.append(("approve_review", review_id))
        return True

    async def reject_review(self, review_id: int) -> bool:
        self.calls.append(("reject_review", review_id))
        return True

    def _index(self, collection_id: str) -> int:
        for index, collection in enumerate(self.collections):
            if collection.id == collection_id:
                return index
        raise ValueError(f"unknown collection {collection_id}")


def make_message(
    *,
    text: str | None = None,
    user_id: int = OWNER_ID,
    chat_type: ChatType = ChatType.PRIVATE,
    chat_id: int = CHAT_ID,
    message_id: int = 10,
) -> Message:
    return Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type=chat_type),
        from_user=User(id=user_id, is_bot=False, first_name="Owner"),
        text=text,
    )


def make_callback(
    data: str,
    *,
    user_id: int = OWNER_ID,
    chat_type: ChatType = ChatType.PRIVATE,
    message_id: int = 77,
) -> CallbackQuery:
    return CallbackQuery(
        id="callback-1",
        from_user=User(id=user_id, is_bot=False, first_name="Owner"),
        chat_instance="chat-instance",
        message=make_message(
            chat_type=chat_type,
            message_id=message_id,
        ),
        data=data,
    )


@pytest.fixture
def control() -> FakeControlService:
    return FakeControlService()


@pytest.fixture
def handlers(settings: Settings, control: FakeControlService) -> ControlHandlers:
    emoji = cast(EmojiResolver, PlainEmoji())
    renderer = PanelRenderer(emoji, settings)
    return ControlHandlers(control, settings, renderer, emoji)


def rich_html(bot: FakeBot) -> str:
    assert bot.rich
    return bot.rich[-1][1].html or ""


async def test_start_renders_dashboard_for_owner(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_start(make_message(text="/start"), bot)  # type: ignore[arg-type]

    html = rich_html(bot)
    assert "Telefy" in html
    assert "Road Trip" in html
    assert f"<code>{CHANNEL_ID}</code>" in html
    assert 'data="tf:add"' in html
    assert control.calls == [("dashboard", CHANNEL_ID)]
    assert bot.messages == []


async def test_panel_and_help_also_render_dashboard(handlers: ControlHandlers) -> None:
    bot = FakeBot()

    await handlers.on_panel(make_message(text="/panel"), bot)  # type: ignore[arg-type]
    await handlers.on_help(make_message(text="/help"), bot)  # type: ignore[arg-type]

    assert len(bot.rich) == 2
    assert "Telefy" in rich_html(bot)
    assert bot.deleted == [(CHAT_ID, 101)]


async def test_non_owner_and_group_messages_are_ignored(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()
    link = "https://open.spotify.com/playlist/ABC123"

    await handlers.on_start(make_message(text="/start", user_id=2), bot)  # type: ignore[arg-type]
    await handlers.on_start(  # type: ignore[arg-type]
        make_message(text="/start", chat_type=ChatType.GROUP), bot
    )
    await handlers.on_text(make_message(text=link, user_id=2), bot)  # type: ignore[arg-type]

    assert bot.rich == []
    assert bot.messages == []
    assert control.calls == []


async def test_playlist_link_is_added_and_synced(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_text(  # type: ignore[arg-type]
        make_message(
            text=(
                "https://open.spotify.com/intl-ru/playlist/ABC123?si=tracking"
            )
        ),
        bot,
    )

    assert (
        "add_playlist",
        "https://open.spotify.com/playlist/ABC123",
        CHANNEL_ID,
    ) in control.calls
    assert ("sync", CHANNEL_ID) in control.calls
    html = rich_html(bot)
    assert "Fresh Finds" in html
    assert "добавлен" in html
    assert "Проверка" in html


async def test_playlist_stays_saved_when_first_sync_fails(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    async def broken_sync(channel_id: int) -> SyncSummary:
        control.calls.append(("sync", channel_id))
        raise RuntimeError("sync exploded")

    control.sync = broken_sync  # type: ignore[method-assign]
    bot = FakeBot()

    await handlers.on_text(  # type: ignore[arg-type]
        make_message(text="https://open.spotify.com/playlist/ABC123"), bot
    )

    html = rich_html(bot)
    assert "сохранён" in html
    assert "sync exploded" in html
    assert "Догрузка повторится" in html


def test_sync_notice_reports_source_errors() -> None:
    notice = _sync_notice(SyncSummary(added=1, errors=("Mix: 403",)))

    assert "добавлено 1" in notice
    assert "не удалось: Mix: 403" in notice


async def test_spotify_uri_is_canonicalized(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_text(  # type: ignore[arg-type]
        make_message(text="spotify:playlist:XYZ789"), bot
    )

    assert ("add_playlist", "spotify:playlist:XYZ789", CHANNEL_ID) in control.calls


async def test_invalid_owner_text_shows_error_panel(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_text(make_message(text="hello there"), bot)  # type: ignore[arg-type]

    assert not any(call[0] == "add_playlist" for call in control.calls)
    html = rich_html(bot)
    assert "Ошибка" in html
    assert 'data="tf:home"' in html


async def test_add_failure_shows_error_and_does_not_sync(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    control.add_error = PlaylistError("playlist is private")
    bot = FakeBot()

    await handlers.on_text(  # type: ignore[arg-type]
        make_message(text="https://open.spotify.com/playlist/BAD"), bot
    )

    assert not any(call[0] == "sync" for call in control.calls)
    html = rich_html(bot)
    assert "Ошибка" in html
    assert "playlist is private" in html


async def test_sync_callback_answers_replaces_panel_and_reports(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:sync"), bot)  # type: ignore[arg-type]

    assert bot.answers == [("callback-1", None)]
    assert ("sync", CHANNEL_ID) in control.calls
    assert bot.deleted == [(CHAT_ID, 77)]
    html = rich_html(bot)
    assert "Проверка" in html
    assert "добавлено 2" in html


async def test_add_callback_sends_prompt_without_service_calls(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:add"), bot)  # type: ignore[arg-type]

    assert bot.answers == [("callback-1", None)]
    assert control.calls == []
    assert bot.deleted == [(CHAT_ID, 77)]
    html = rich_html(bot)
    assert "Новый плейлист" in html
    assert 'data="tf:home"' in html


async def test_coverage_callback_renders_coverage(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:coverage"), bot)  # type: ignore[arg-type]

    assert ("coverage", CHANNEL_ID) in control.calls
    assert bot.deleted == [(CHAT_ID, 77)]
    html = rich_html(bot)
    assert "Покрытие" in html
    assert "42.5%" in html
    assert 'data="tf:sync"' in html
    assert 'data="tf:home"' in html


async def test_settings_callback_renders_settings(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:settings"), bot)  # type: ignore[arg-type]

    assert ("dashboard", CHANNEL_ID) in control.calls
    assert bot.deleted == [(CHAT_ID, 77)]
    html = rich_html(bot)
    assert "Настройки" in html
    assert "local,streamrip,ytdlp" in html
    assert 'data="tf:home"' in html


@pytest.mark.parametrize(
    ("callback_data", "paused"),
    [("tf:pause", True), ("tf:resume", False)],
)
async def test_pause_and_resume_callbacks(
    handlers: ControlHandlers,
    control: FakeControlService,
    callback_data: str,
    paused: bool,
) -> None:
    control.paused = not paused
    bot = FakeBot()

    await handlers.on_callback(make_callback(callback_data), bot)  # type: ignore[arg-type]

    assert ("set_paused", paused) in control.calls
    assert control.paused is paused
    assert bot.deleted == [(CHAT_ID, 77)]


async def test_likes_callback_toggles_liked(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:likes"), bot)  # type: ignore[arg-type]

    assert ("toggle_liked", False) in control.calls
    assert control.collections[0].enabled is False


async def test_playlist_toggle_callback_flips_enabled(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:pl:pl-1:toggle"), bot)  # type: ignore[arg-type]

    assert ("toggle_collection", "pl-1", False) in control.calls
    assert control.collections[1].enabled is False
    assert 'data="tf:pl:pl-1:toggle"' in rich_html(bot)


async def test_playlist_remove_callback_deletes_source(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:pl:pl-1:remove"), bot)  # type: ignore[arg-type]

    assert ("remove_collection", "pl-1") in control.calls
    assert all(collection.id != "pl-1" for collection in control.collections)
    assert "удалён" in rich_html(bot)


async def test_home_callback_renders_dashboard(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:home"), bot)  # type: ignore[arg-type]

    assert ("dashboard", CHANNEL_ID) in control.calls
    assert "Telefy" in rich_html(bot)


async def test_review_approve_callback_resets_job(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:review:7:approve"), bot)  # type: ignore[arg-type]

    assert ("approve_review", 7) in control.calls
    assert bot.deleted == [(CHAT_ID, 77)]
    html = rich_html(bot)
    assert "одобрен" in html


async def test_review_reject_callback_cancels_job(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:review:9:reject"), bot)  # type: ignore[arg-type]

    assert ("reject_review", 9) in control.calls
    assert bot.deleted == [(CHAT_ID, 77)]
    html = rich_html(bot)
    assert "пропущен" in html


async def test_unknown_callback_returns_dashboard_with_notice(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(make_callback("tf:what"), bot)  # type: ignore[arg-type]

    assert bot.answers == [("callback-1", None)]
    assert "Неизвестное действие" in rich_html(bot)


async def test_callback_failure_shows_error_panel(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    control.add_error = PlaylistError("backend exploded")
    control.sync_summary = SyncSummary()
    bot = FakeBot()

    async def broken_sync(channel_id: int) -> SyncSummary:
        control.calls.append(("sync", channel_id))
        raise RuntimeError("sync exploded")

    control.sync = broken_sync  # type: ignore[method-assign]

    await handlers.on_callback(make_callback("tf:sync"), bot)  # type: ignore[arg-type]

    html = rich_html(bot)
    assert "Ошибка" in html
    assert "sync exploded" in html


async def test_non_owner_and_group_callbacks_are_ignored(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    bot = FakeBot()

    await handlers.on_callback(  # type: ignore[arg-type]
        make_callback("tf:sync", user_id=2), bot
    )
    await handlers.on_callback(  # type: ignore[arg-type]
        make_callback("tf:sync", chat_type=ChatType.GROUP), bot
    )

    assert bot.answers == []
    assert bot.rich == []
    assert control.calls == []


async def test_rich_rejection_falls_back_to_text_and_main_keyboard(
    handlers: ControlHandlers,
) -> None:
    bot = FakeBot()
    bot.reject_rich = True

    await handlers.on_start(make_message(text="/start"), bot)  # type: ignore[arg-type]

    assert len(bot.rich) == 1
    assert len(bot.messages) == 1
    fallback = bot.messages[0]
    assert fallback["chat_id"] == CHAT_ID
    assert "Telefy" in fallback["text"]
    assert "<h1>" not in fallback["text"]
    assert "<tg-button" not in fallback["text"]
    keyboard = fallback["reply_markup"]
    assert isinstance(keyboard, InlineKeyboardMarkup)
    callbacks = {
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
    }
    assert {
        "tf:add",
        "tf:likes",
        "tf:sync",
        "tf:coverage",
        "tf:settings",
        "tf:pause",
        "tf:pl:pl-1:toggle",
        "tf:pl:pl-1:remove",
    } <= callbacks


async def test_rich_rejection_retries_without_custom_emoji(
    settings: Settings, control: FakeControlService
) -> None:
    emoji = cast(EmojiResolver, PremiumEmoji())
    renderer = PanelRenderer(emoji, settings)
    handlers = ControlHandlers(control, settings, renderer, emoji)
    bot = FakeBot()
    bot.rich_rejections_remaining = 1

    await handlers.on_start(make_message(text="/start"), bot)  # type: ignore[arg-type]

    assert len(bot.rich) == 2
    assert "<tg-emoji" in (bot.rich[0][1].html or "")
    assert "<tg-emoji" not in (bot.rich[1][1].html or "")
    assert 'data="tf:pl:pl-1:toggle"' in (bot.rich[1][1].html or "")
    assert bot.messages == []


async def test_fallback_keyboard_uses_resume_when_paused(
    handlers: ControlHandlers, control: FakeControlService
) -> None:
    control.paused = True
    bot = FakeBot()
    bot.reject_rich = True

    await handlers.on_start(make_message(text="/start"), bot)  # type: ignore[arg-type]

    keyboard = bot.messages[0]["reply_markup"]
    callbacks = {
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
    }
    assert "tf:resume" in callbacks
    assert "tf:pause" not in callbacks


def test_register_control_handlers_attaches_owner_panel(
    settings: Settings, control: FakeControlService
) -> None:
    emoji = cast(EmojiResolver, PlainEmoji())
    renderer = PanelRenderer(emoji, settings)
    dispatcher = Dispatcher()

    handlers = register_control_handlers(
        dispatcher, control, settings, renderer, emoji
    )

    assert isinstance(handlers, ControlHandlers)
    message_handlers = {
        handler.callback.__name__ for handler in dispatcher.message.handlers
    }
    assert {
        "on_start",
        "on_panel",
        "on_help",
        "on_text",
    } <= message_handlers
    assert any(
        handler.callback.__name__ == "on_callback"
        for handler in dispatcher.callback_query.handlers
    )


async def test_registered_dispatcher_routes_start_command(
    settings: Settings, control: FakeControlService
) -> None:
    emoji = cast(EmojiResolver, PlainEmoji())
    renderer = PanelRenderer(emoji, settings)
    dispatcher = Dispatcher()
    register_control_handlers(dispatcher, control, settings, renderer, emoji)
    bot = FakeBot()

    await dispatcher.feed_update(
        bot,  # type: ignore[arg-type]
        Update(update_id=1, message=make_message(text="/start")),
    )

    assert len(bot.rich) == 1
    assert "Telefy" in rich_html(bot)


def test_extract_playlist_link_accepts_urls_and_uris() -> None:
    assert (
        extract_playlist_link(
            "listen: https://open.spotify.com/intl-ru/playlist/ID1?si=x"
        )
        == "https://open.spotify.com/playlist/ID1"
    )
    assert extract_playlist_link("spotify:playlist:ID2") == "spotify:playlist:ID2"
    assert extract_playlist_link("https://open.spotify.com/track/ID3") is None
    assert extract_playlist_link(None) is None


def test_rich_to_plain_strips_markup_and_buttons() -> None:
    text = rich_to_plain(
        "<h1>Telefy</h1><p>a &amp; b</p>"
        "<table><tr><td>one</td><td>two</td></tr></table>"
        '<tg-button-row><tg-button data="tf:add">Add</tg-button></tg-button-row>'
    )

    assert "Telefy" in text
    assert "a & b" in text
    assert "one | two" in text
    assert "Add" not in text
    assert "<" not in text
