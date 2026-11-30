"""Rich panel rendering: status, source table, buttons and escaping."""

from __future__ import annotations

from typing import cast

from spotify_bot.config import Settings
from spotify_bot.control.contracts import CoverageSummary, DashboardData
from spotify_bot.models import Collection
from spotify_bot.telegram.control_panel import PanelRenderer
from spotify_bot.telegram.emoji import EmojiResolver


class FakeEmoji:
    def html(self, glyph: str, fallback: str | None = None) -> str:
        return f'<tg-emoji emoji-id="42">{glyph}</tg-emoji>'


class PlainEmoji:
    def html(self, glyph: str, fallback: str | None = None) -> str:
        return fallback if fallback is not None else glyph


def make_renderer(settings: Settings) -> PanelRenderer:
    return PanelRenderer(cast(EmojiResolver, FakeEmoji()), settings)


def make_plain_renderer(settings: Settings) -> PanelRenderer:
    return PanelRenderer(cast(EmojiResolver, PlainEmoji()), settings)


def collection(
    *,
    collection_id: str = "pl-1",
    kind: str = "playlist",
    name: str = "Road Trip",
    track_count: int | None = 10,
    enabled: bool = True,
    backfill_pending: bool = False,
) -> Collection:
    return Collection(
        id=collection_id,
        kind=kind,  # type: ignore[arg-type]
        name=name,
        track_count=track_count,
        enabled=enabled,
        backfill_pending=backfill_pending,
    )


def dashboard(
    collections: tuple[Collection, ...],
    *,
    paused: bool = False,
    prod_enabled: bool = False,
) -> DashboardData:
    return DashboardData(
        collections=collections,
        active_channel_id=200,
        prod_enabled=prod_enabled,
        paused=paused,
        posted=7,
        total_tracks=10,
    )


def test_dashboard_has_status_table_and_main_buttons(settings: Settings) -> None:
    data = dashboard(
        (
            collection(
                collection_id="liked",
                kind="liked",
                name="Избранное",
                track_count=50,
                backfill_pending=True,
            ),
            collection(name="Road <Trip> & More", backfill_pending=True),
            collection(collection_id="pl-2", name="Chill", enabled=False),
        ),
        paused=True,
    )

    html = make_renderer(settings).dashboard(data)

    assert "<h1>" in html
    assert "Telefy" in html
    assert "тест" in html
    assert "<code>200</code>" in html
    assert "Пауза" in html
    assert "<tg-emoji" in html
    assert "Road &lt;Trip&gt; &amp; More" in html
    assert html.count("Road &lt;Trip&gt; &amp; More") >= 2
    assert "догрузка" in html
    assert "выключен" in html
    assert "активен" not in html
    assert "<b>7</b> из <b>10</b>" in html
    for action in (
        'data="tf:add"',
        'data="tf:likes"',
        'data="tf:sync"',
        'data="tf:coverage"',
        'data="tf:settings"',
        'data="tf:resume"',
    ):
        assert action in html
    assert 'data="tf:pl:pl-1:toggle"' in html
    assert 'data="tf:pl:pl-1:remove"' in html
    assert 'data="tf:pl:pl-2:toggle"' in html
    assert 'data="tf:pl:liked:toggle"' not in html
    assert 'data="tf:pl:liked:remove"' not in html


def test_main_button_labels_match_spec(settings: Settings) -> None:
    html = make_plain_renderer(settings).dashboard(dashboard((), paused=False))

    assert ">+ Плейлист</tg-button>" in html
    assert ">♥ Избранное</tg-button>" in html
    assert ">↻ Проверить</tg-button>" in html
    assert ">📊 Покрытие</tg-button>" in html
    assert ">⚙ Настройки</tg-button>" in html
    assert ">Пауза</tg-button>" in html


def test_dashboard_shows_collection_error(settings: Settings) -> None:
    broken = Collection(
        id="pl-1",
        kind="playlist",
        name="Broken",
        last_error="Spotify 403 <forbidden>",
    )

    html = make_renderer(settings).dashboard(dashboard((broken,)))

    assert "Spotify 403 &lt;forbidden&gt;" in html
    assert 'data="tf:pl:pl-1:toggle"' in html
    assert 'data="tf:pl:pl-1:remove"' in html


def test_premium_emoji_is_used_inside_buttons(settings: Settings) -> None:
    html = make_renderer(settings).dashboard(dashboard((), paused=True))

    assert '<tg-emoji emoji-id="42">➕</tg-emoji> Плейлист' in html
    assert '<tg-emoji emoji-id="42">❤️</tg-emoji> Избранное' in html
    assert '<tg-emoji emoji-id="42">🔄</tg-emoji> Проверить' in html


def test_dashboard_pause_button_follows_active_state(settings: Settings) -> None:
    html = make_renderer(settings).dashboard(dashboard((), paused=False))

    assert "Активен" in html
    assert 'data="tf:pause"' in html
    assert 'data="tf:resume"' not in html


def test_dashboard_shows_prod_and_steady_state(settings: Settings) -> None:
    html = make_renderer(settings).dashboard(
        dashboard((collection(),), prod_enabled=True, paused=False)
    )

    assert "прод" in html
    assert "активен" in html
    assert "выключен" not in html


def test_long_playlist_name_is_truncated_in_buttons(settings: Settings) -> None:
    name = "A" * 100

    html = make_renderer(settings).dashboard(dashboard((collection(name=name),)))

    assert "A" * 31 + "…" in html
    assert 'data="tf:pl:pl-1:toggle"' in html


def test_collection_id_is_escaped_in_callback_data(settings: Settings) -> None:
    html = make_renderer(settings).dashboard(
        dashboard((collection(collection_id='a"b<c'),))
    )

    assert 'data="tf:pl:a&quot;b&lt;c:toggle"' in html


def test_add_prompt_points_back_home(settings: Settings) -> None:
    html = make_renderer(settings).add_prompt()

    assert "Новый плейлист" in html
    assert "open.spotify.com/playlist" in html
    assert 'data="tf:home"' in html


def test_settings_panel_is_read_only_and_shows_limits(settings: Settings) -> None:
    data = dashboard((collection(),), paused=True, prod_enabled=True)

    html = make_renderer(settings).settings_panel(data)

    assert "Настройки" in html
    assert "прод" in html
    assert "<code>200</code>" in html
    assert "10" in html
    assert "3" in html
    assert "local,streamrip,ytdlp" in html
    assert "да" in html
    assert 'data="tf:home"' in html


def test_coverage_panel_limits_missing_tracks_to_five(settings: Settings) -> None:
    missing = tuple(
        (f"Artist {index} - Song {index}", f"reason {index}")
        for index in range(1, 8)
    )
    data = CoverageSummary(
        percent=42.5,
        total=40,
        covered=17,
        posted=12,
        missing=missing,
    )

    html = make_renderer(settings).coverage_panel(data)

    assert "42.5%" in html
    assert "<b>40</b>" in html
    assert "<b>17</b>" in html
    assert "<b>12</b>" in html
    assert "Artist 1 - Song 1 — reason 1" in html
    assert "Artist 5 - Song 5 — reason 5" in html
    assert "Artist 6" not in html
    assert "и ещё 2" in html
    assert 'data="tf:home"' in html
    assert 'data="tf:sync"' in html


def test_coverage_panel_without_missing_tracks(settings: Settings) -> None:
    html = make_renderer(settings).coverage_panel(
        CoverageSummary(percent=100.0, total=2, covered=2, posted=2)
    )

    assert "Все треки в наличии." in html


def test_error_panel_escapes_message_and_returns_home(settings: Settings) -> None:
    html = make_renderer(settings).error_panel("bad <link> & stuff")

    assert "Ошибка" in html
    assert "bad &lt;link&gt; &amp; stuff" in html
    assert 'data="tf:home"' in html
