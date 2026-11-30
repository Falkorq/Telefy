"""Premium custom emoji resolved from the ``TgAndroidIcons`` sticker set."""

from __future__ import annotations

import logging

from aiogram import Bot

logger = logging.getLogger(__name__)

STICKER_SET_NAME = "TgAndroidIcons"

# The sticker set uses a few glyphs without the variation selector that UI
# copy normally carries. Keep the UI readable and resolve these aliases.
_ALIASES: dict[str, str] = {
    "+": "➕",
    "♥": "❤",
    "↻": "🔄",
    "⚙️": "⚙",
    "▶": "⏩",
    "▶️": "⏩",
    "🗑️": "🗑",
    "⚠": "⚠️",
    "📡": "📶",
}


class EmojiResolver:
    """Map ordinary emoji glyphs to Telegram premium custom emoji IDs.

    The sticker set is runtime data: IDs are never hardcoded. A failed lookup
    is not fatal and simply leaves the resolver with no premium emoji.
    """

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._ids: dict[str, str] = {}

    async def load(self) -> None:
        """Fetch the sticker set and cache ``emoji -> custom_emoji_id``."""
        self._ids = {}
        try:
            sticker_set = await self.bot.get_sticker_set(STICKER_SET_NAME)
        except Exception as exc:  # noqa: BLE001 - panels must work without premium emoji
            logger.warning("cannot load %s premium emoji: %s", STICKER_SET_NAME, exc)
            return

        ids: dict[str, str] = {}
        try:
            for sticker in sticker_set.stickers:
                glyph = sticker.emoji
                emoji_id = sticker.custom_emoji_id
                if glyph and emoji_id:
                    ids.setdefault(glyph, emoji_id)
        except Exception as exc:  # noqa: BLE001 - malformed sticker sets are not fatal
            logger.warning("cannot parse %s premium emoji: %s", STICKER_SET_NAME, exc)
            return
        self._ids = ids

    def html(self, glyph: str, fallback: str | None = None) -> str:
        """Return the premium emoji tag when known, else an ordinary glyph."""
        ordinary = fallback if fallback is not None else glyph
        key = _ALIASES.get(glyph, glyph)
        emoji_id = self._ids.get(key) or self._ids.get(glyph)
        if emoji_id is None:
            return ordinary
        return f'<tg-emoji emoji-id="{emoji_id}">{glyph}</tg-emoji>'
