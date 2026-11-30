"""Render the owner control panel as Telegram rich-message HTML."""

from __future__ import annotations

import html
from dataclasses import dataclass

from ..config import Settings
from ..control.contracts import CoverageSummary, DashboardData
from ..models import Collection
from .emoji import EmojiResolver

MAX_BUTTON_LABEL = 32
MODE_TEST = "тест"
MODE_PROD = "прод"
STATE_DISABLED = "выключен"
STATE_BACKFILL = "догрузка"
STATE_STEADY = "активен"


def _escape(value: object) -> str:
    return html.escape(str(value), quote=False)


def _attr(value: object) -> str:
    return html.escape(str(value), quote=True)


def _display_name(name: str | None) -> str:
    collapsed = " ".join((name or "").split())
    return collapsed or "Без названия"


def _truncate(value: str, limit: int = MAX_BUTTON_LABEL) -> str:
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def _number(value: float) -> str:
    return f"{float(value):g}"


def _collection_state(collection: Collection) -> str:
    if not collection.enabled:
        return STATE_DISABLED
    if collection.backfill_pending:
        return STATE_BACKFILL
    return STATE_STEADY


def _missing_label(primary: str, secondary: str) -> str:
    if primary and secondary:
        return f"{primary} — {secondary}"
    return primary or secondary or "Без названия"


@dataclass(frozen=True)
class PanelAction:
    """One action rendered both as a rich button and an inline button."""

    label: str
    callback_data: str
    style: str | None = None
    glyph: str | None = None
    fallback_glyph: str | None = None


def dashboard_action_rows(
    data: DashboardData,
) -> tuple[tuple[PanelAction, ...], ...]:
    """Single source of truth for rich buttons and the plain fallback."""
    main = [
        PanelAction("Плейлист", "tf:add", "primary", "➕", "+"),
        PanelAction("Избранное", "tf:likes", glyph="❤️", fallback_glyph="♥"),
        PanelAction("Проверить", "tf:sync", glyph="🔄", fallback_glyph="↻"),
        PanelAction("Покрытие", "tf:coverage", glyph="📊"),
        PanelAction("Настройки", "tf:settings", glyph="⚙"),
        (
            PanelAction(
                "Продолжить",
                "tf:resume",
                "success",
                "⏩",
                "▶",
            )
            if data.paused
            else PanelAction("Пауза", "tf:pause", "danger")
        ),
    ]
    rows: list[tuple[PanelAction, ...]] = [
        (main[0], main[1]),
        (main[2], main[3]),
        (main[4], main[5]),
    ]
    for collection in data.collections:
        if collection.kind != "playlist":
            continue
        enabled = collection.enabled
        glyph = "🚫" if enabled else "✅"
        fallback = glyph
        rows.append(
            (
                PanelAction(
                    _truncate(_display_name(collection.name)),
                    f"tf:pl:{collection.id}:toggle",
                    "danger" if enabled else "success",
                    glyph,
                    fallback,
                ),
                PanelAction(
                    "Удалить",
                    f"tf:pl:{collection.id}:remove",
                    "danger",
                    "🗑",
                ),
            )
        )
    return tuple(rows)


class PanelRenderer:
    """Build rich HTML panels and their action buttons."""

    def __init__(self, emoji: EmojiResolver, settings: Settings) -> None:
        self.emoji = emoji
        self.settings = settings

    def _button(
        self,
        callback_data: str,
        label: str,
        *,
        style: str | None = None,
    ) -> str:
        style_attr = f' style="{_attr(style)}"' if style is not None else ""
        return (
            f'<tg-button type="callback_data"{style_attr} '
            f'data="{_attr(callback_data)}">{label}</tg-button>'
        )

    def _row(self, *buttons: str) -> str:
        return "<tg-button-row>" + "".join(buttons) + "</tg-button-row>"

    def _action_button(self, action: PanelAction) -> str:
        label = _escape(action.label)
        if action.glyph:
            label = (
                f"{self.emoji.html(action.glyph, action.fallback_glyph)} "
                f"{label}"
            )
        return self._button(
            action.callback_data,
            label,
            style=action.style,
        )

    def _action_rows(self, data: DashboardData) -> list[str]:
        return [
            self._row(*(self._action_button(action) for action in row))
            for row in dashboard_action_rows(data)
        ]

    def dashboard(self, data: DashboardData, notice: str | None = None) -> str:
        """Main panel: status, source table and every action."""
        mode = MODE_PROD if data.prod_enabled else MODE_TEST
        if data.paused:
            status = "<b>Пауза</b>"
        else:
            status = f"{self.emoji.html('✅')} <b>Активен</b>"
        lines = [
            f"<h1>{self.emoji.html('🎧')} Telefy</h1>",
            (
                f"<p>{self.emoji.html('📶')} <b>Режим:</b> {mode} · "
                f"<b>Канал:</b> <code>{data.active_channel_id}</code> · "
                f"<b>Статус:</b> {status}</p>"
            ),
        ]
        if notice:
            lines.append(
                f"<blockquote>{self.emoji.html('✅')} "
                f"<b>{_escape(notice)}</b></blockquote>"
            )

        lines.append("<table bordered striped compact>")
        lines.append("<tr><th>Источник</th><th>Треков</th><th>Статус</th></tr>")
        for collection in data.collections:
            count = "—" if collection.track_count is None else collection.track_count
            lines.append(
                "<tr>"
                f"<td>{_escape(_display_name(collection.name))}</td>"
                f"<td>{_escape(count)}</td>"
                f"<td>{_escape(_collection_state(collection))}</td>"
                "</tr>"
            )
        if not data.collections:
            lines.append('<tr><td colspan="3">Источников пока нет</td></tr>')
        lines.append("</table>")

        lines.append(
            f"<p>{self.emoji.html('📦')} Опубликовано: "
            f"<b>{data.posted}</b> из <b>{data.total_tracks}</b></p>"
        )
        for collection in data.collections:
            if not collection.last_error:
                continue
            lines.append(
                f"<blockquote>{self.emoji.html('⚠️', '⚠')} "
                f"<b>{_escape(_display_name(collection.name))}</b>: "
                f"{_escape(collection.last_error[:300])}</blockquote>"
            )
        lines.extend(self._action_rows(data))
        return "\n".join(lines)

    def add_prompt(self) -> str:
        """Instruction shown after pressing ``+ Плейлист``."""
        return "\n".join(
            [
                f"<h1>{self.emoji.html('➕')} Новый плейлист</h1>",
                "<p>Пришли ссылку на плейлист Spotify отдельным сообщением.</p>",
                "<p><code>https://open.spotify.com/playlist/…</code></p>",
                (
                    "<p>Текущие треки попадут в backfill, новые — "
                    "в steady.</p>"
                ),
                self._row(
                    self._button(
                        "tf:home",
                        f"{self.emoji.html('🏠')} Панель",
                        style="primary",
                    )
                ),
            ]
        )

    def settings_panel(self, data: DashboardData) -> str:
        """Read-only settings; prod/test changes require a restart."""
        mode = MODE_PROD if data.prod_enabled else MODE_TEST
        paused = "да" if data.paused else "нет"
        rows = [
            ("Режим", f"<b>{mode}</b>"),
            ("Канал", f"<code>{data.active_channel_id}</code>"),
            ("Догрузка", f"каждые {_number(self.settings.backfill_interval_min)} мин"),
            ("Стабильно", f"каждые {_number(self.settings.steady_interval_h)} ч"),
            ("Провайдер", _escape(self.settings.audio_provider_order)),
            ("Пауза", f"<b>{paused}</b>"),
        ]
        lines = [
            f"<h1>{self.emoji.html('⚙')} Настройки</h1>",
            "<table bordered striped compact>",
            "<tr><th>Параметр</th><th>Значение</th></tr>",
        ]
        lines.extend(f"<tr><td>{label}</td><td>{value}</td></tr>" for label, value in rows)
        lines.extend(
            [
                "</table>",
                "<p>Режим и интервалы задаются окружением и меняются перезапуском.</p>",
                self._row(
                    self._button(
                        "tf:home",
                        f"{self.emoji.html('🏠')} Панель",
                        style="primary",
                    )
                ),
            ]
        )
        return "\n".join(lines)

    def coverage_panel(self, data: CoverageSummary) -> str:
        """Coverage summary with the first five missing tracks."""
        lines = [
            f"<h1>{self.emoji.html('📊')} Покрытие</h1>",
            f"<p><b>{data.percent:.1f}%</b> покрыто</p>",
            (
                f"<p>Всего: <b>{data.total}</b> · "
                f"В наличии: <b>{data.covered}</b> · "
                f"Опубликовано: <b>{data.posted}</b></p>"
            ),
        ]
        if data.missing:
            lines.append("<h2>Нет в наличии</h2>")
            lines.append("<ul>")
            for primary, secondary in data.missing[:5]:
                lines.append(f"<li>{_escape(_missing_label(primary, secondary))}</li>")
            lines.append("</ul>")
            if len(data.missing) > 5:
                lines.append(f"<p>… и ещё {len(data.missing) - 5}.</p>")
        else:
            lines.append("<p>Все треки в наличии.</p>")
        lines.append(
            self._row(
                self._button(
                    "tf:sync", f"{self.emoji.html('↻')} Проверить", style="primary"
                ),
                self._button(
                    "tf:home", f"{self.emoji.html('🏠')} Панель"
                ),
            )
        )
        return "\n".join(lines)

    def error_panel(self, message: str) -> str:
        """Owner-facing error with an escape hatch back to the dashboard."""
        return "\n".join(
            [
                f"<h1>{self.emoji.html('⚠️')} Ошибка</h1>",
                f"<blockquote>{_escape(message)}</blockquote>",
                self._row(
                    self._button(
                        "tf:home",
                        f"{self.emoji.html('🏠')} Панель",
                        style="primary",
                    )
                ),
            ]
        )
