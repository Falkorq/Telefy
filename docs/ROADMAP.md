# ROADMAP

Состояние берётся из `git log` и этого файла. Дизайн-документ: `docs/superpowers/specs/2026-11-29-spotify-bot-design.md`. План: `docs/superpowers/plans/2026-11-29-spotify-bot.md`.

## Сейчас

- 2026-11-29: дизайн утверждён владельцем: карточка 1440×1080 (4:3), 8 чипов, ref в `docs/ref.png`, макет в `docs/preview/card-mockup.png`. План написан, ждёт review и выбора способа исполнения. Кода ещё нет. Прод-канал начинаем с чистого архива; старые посты очистить до запуска.

## Фазы

### 0. Дизайн

- [x] Восстановить старый бриф, зафиксировать гибрид (pull + manual).
- [x] Выбрать цепочку аудио-провайдеров.
- [x] Написать дизайн-документ.
- [x] Builder check.
- [x] Утверждение владельца (4:3, 8 чипов).
- [x] План написан.
- [ ] Review плана и выбор способа исполнения.
- [ ] Реализация.

### 1. Скелет

- [ ] `pyproject.toml`, зависимости, ruff/mypy/pytest.
- [ ] Config, logging, SQLite, миграции.
- [ ] CLI-каркас, `.env.example`, `.gitignore`, `.dockerignore`.
- [ ] `bot doctor` (env/DB/fonts/ffmpeg/yt-dlp/Deno).

### 2. Spotify

- [ ] OAuth PKCE + `bot auth`, refresh-token в SQLite.
- [ ] Poll liked/playlists, пагинация, 429, active sources.
- [ ] Нормализация и каскад матчинга.
- [ ] `bot coverage` + `missing.csv`.

### 3. Аудио

- [ ] Local scan `INBOX/`, `files`.
- [ ] streamrip provider (optional).
- [ ] yt-dlp provider + Deno/cookies.
- [ ] Проверка кандидата, транскод M4A AAC 320, лимиты.
- [ ] `KEEP_AUDIO`, cleanup, disk guard.

### 4. Карточка

- [ ] Палитра, шрифты, иконки, лицензии.
- [ ] Раскладка 1440×1080 (4:3), обложка, чипы, панель, декор.
- [ ] Автоподбор кегля, эллипсис, плейсхолдер.
- [ ] `bot render --dry-run` → 3 PNG.

### 5. Telegram

- [ ] Sender: photo + audio + thumbnail + caption + Odesli.
- [ ] Manual handler: file/link, priority, dedup.
- [ ] Safe publish, delete raw, ЛС владельцу.
- [ ] Test/prod guard, игнор своих постов.

### 6. Планировщик и эксплуатация

- [ ] Backfill/steady tick, claim, retry, crash recovery.
- [ ] Backup 7, cleanup, `/healthz`.
- [ ] Dockerfile, compose, volumes, healthcheck.
- [ ] Логи без секретов.

### 7. Гейты

- [ ] `ruff check .`
- [ ] `mypy .`
- [ ] `pytest -q`
- [ ] 3 PNG.
- [ ] Test channel: mp3, flac, link, duplicate, restart, scheduled.
- [ ] Coverage ≥85% или честный отчёт.
- [ ] Прод: очистить старые посты (или подтвердить повторы), `PROD_ENABLED=true`, один живой пост.

## Инварианты

- Не писать в прод до отмашки.
- Сырое не удалять до успешной публикации.
- Коммиты только явными путями.
- Провал гейта — откат ветки и полный текст ошибки.
- Секреты не в git/образ/логи.
