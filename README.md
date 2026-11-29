# spotify-bot-v3

Личный Telegram-канал, который сам наполняется треками из Spotify: плейлисты и «Мне нравится» → карточка 1440×1080 (4:3) + аудио. Ручной дроп файла или Spotify-ссылки в канал — дополнительный вход.

**Статус:** реализация v3; эксплуатация — `docs/RUNBOOK.md`.

- Дизайн: `docs/superpowers/specs/2026-11-29-spotify-bot-design.md`
- Решения: `docs/DECISIONS.md`
- План: `docs/ROADMAP.md`
- Руководство: `docs/RUNBOOK.md`
- Референс: `docs/ref.png` (положить сюда)

## Установка для разработки

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev,audio]"
```

`[audio]` содержит только `yt-dlp`. `streamrip` опционален и не входит в
extra: streamrip 2.x требует `Pillow<11`, а рендер карточек — `Pillow>=11`.
Для локального streamrip используйте отдельное окружение:

```bash
python -m venv .venv-streamrip
.venv-streamrip/bin/pip install streamrip==2.1.0
.venv-streamrip/bin/rip --config-path STATE/streamrip.toml url <tidal-or-qobuz-url>
```

Затем укажите `STREAMRIP_CONFIG=STATE/streamrip.toml` в `.env`. Docker-образ
делает это автоматически (`/opt/streamrip`) и вызывает `rip` как subprocess.

Секреты — только в `.env`, не в git и не в образе.
