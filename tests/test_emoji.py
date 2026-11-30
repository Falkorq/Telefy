"""Premium emoji resolution from the runtime sticker set."""

from __future__ import annotations

from types import SimpleNamespace

from spotify_bot.telegram.emoji import STICKER_SET_NAME, EmojiResolver


class FakeStickerBot:
    def __init__(
        self,
        stickers: list[SimpleNamespace] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.stickers = stickers or []
        self.error = error
        self.calls: list[str] = []

    async def get_sticker_set(self, name: str) -> SimpleNamespace:
        self.calls.append(name)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(stickers=self.stickers)


async def test_load_maps_glyphs_to_custom_emoji_ids() -> None:
    bot = FakeStickerBot(
        [
            SimpleNamespace(emoji="🎧", custom_emoji_id="111"),
            SimpleNamespace(emoji="❤", custom_emoji_id="222"),
            SimpleNamespace(emoji=None, custom_emoji_id="333"),
            SimpleNamespace(emoji="🎧", custom_emoji_id="444"),
        ]
    )
    resolver = EmojiResolver(bot)  # type: ignore[arg-type]

    await resolver.load()

    assert bot.calls == [STICKER_SET_NAME]
    assert (
        resolver.html("🎧")
        == '<tg-emoji emoji-id="111">🎧</tg-emoji>'
    )
    assert (
        resolver.html("♥")
        == '<tg-emoji emoji-id="222">♥</tg-emoji>'
    )


async def test_unresolved_glyph_uses_fallback_or_plain_glyph() -> None:
    resolver = EmojiResolver(FakeStickerBot())  # type: ignore[arg-type]

    await resolver.load()

    assert resolver.html("🎧") == "🎧"
    assert resolver.html("🎧", fallback="♪") == "♪"


async def test_sticker_set_failure_degrades_to_plain_emoji() -> None:
    resolver = EmojiResolver(
        FakeStickerBot(error=RuntimeError("sticker set is unavailable"))  # type: ignore[arg-type]
    )

    await resolver.load()

    assert resolver.html("🎧") == "🎧"
    assert resolver.html("♥", fallback="♡") == "♡"


async def test_variation_selector_aliases_resolve_to_sticker_keys() -> None:
    bot = FakeStickerBot(
        [
            SimpleNamespace(emoji="⚙", custom_emoji_id="555"),
            SimpleNamespace(emoji="📶", custom_emoji_id="666"),
        ]
    )
    resolver = EmojiResolver(bot)  # type: ignore[arg-type]

    await resolver.load()

    assert (
        resolver.html("⚙️")
        == '<tg-emoji emoji-id="555">⚙️</tg-emoji>'
    )
    assert (
        resolver.html("📡")
        == '<tg-emoji emoji-id="666">📡</tg-emoji>'
    )


async def test_previous_cache_is_cleared_when_reload_fails() -> None:
    bot = FakeStickerBot([SimpleNamespace(emoji="🎧", custom_emoji_id="111")])
    resolver = EmojiResolver(bot)  # type: ignore[arg-type]
    await resolver.load()
    assert "tg-emoji" in resolver.html("🎧")

    bot.error = RuntimeError("boom")
    await resolver.load()

    assert resolver.html("🎧") == "🎧"
