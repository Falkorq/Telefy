# ROADMAP

Состояние берётся из `git log` и этого файла. Дизайн-документ: `docs/superpowers/specs/2026-11-29-spotify-bot-design.md`. План: `docs/superpowers/plans/2026-11-29-spotify-bot.md`.

## Сейчас

- 2026-11-29: v3 + owner control panel готовы. Автоматические гейты: `ruff`/`mypy` clean, `pytest` 538 passed / 4 skipped, `render --dry-run` 3 PNG 1440×1080 (verified). Ветка `main` (код `2617eb4`), отчёт: `docs/REPORT.md`.
- Control panel: same bot owner DM, dynamic `collections`, playlist-link add + backfill, liked toggle, sync/coverage/pause, rich messages + `TgAndroidIcons` fallback. Live rich/Docker gates не прогонялись.
- Живые гейты не прогонялись: нет реальных Telegram/Spotify credentials, тест-канала и Docker daemon. Coverage на реальной библиотеке не измерен; FLAC-транскод проверен только синтетическим fixture. Прод-канал не трогали.
- Перед live: заполнить `.env`, `bot auth`, `bot coverage --fetch`, `bot backfill --dry-run`, Docker/local Bot API, затем чеклист `docs/RUNBOOK.md`; старые посты прода очистить или подтвердить повторы.

## Фазы

### 0. Дизайн

- [x] Восстановить старый бриф, зафиксировать гибрид (pull + manual).
- [x] Выбрать цепочку аудио-провайдеров.
- [x] Написать дизайн-документ.
- [x] Builder check.
- [x] Утверждение владельца (4:3, 8 чипов).
- [x] План написан.
- [x] Review плана и выбор способа исполнения (subagent-driven).
- [x] Реализация.

### 1. Скелет

- [x] `pyproject.toml`, зависимости, ruff/mypy/pytest.
- [x] Config, logging, SQLite, миграции.
- [x] CLI-каркас, `.env.example`, `.gitignore`, `.dockerignore`.
- [x] `bot doctor` (env/DB/fonts/ffmpeg/yt-dlp/Deno).

### 2. Spotify

- [x] OAuth PKCE + `bot auth`, refresh-token в SQLite.
- [x] Poll liked/playlists, пагинация, 429, active sources.
- [x] Нормализация и каскад матчинга.
- [x] `bot coverage` + `missing.csv`.

### 3. Аудио

- [x] Local scan `INBOX/`, `files`.
- [x] streamrip provider (optional, `STREAMRIP_CONFIG`).
- [x] yt-dlp provider + Deno/cookies.
- [x] Проверка кандидата, транскод M4A AAC 320, лимиты.
- [x] `KEEP_AUDIO`, cleanup, disk guard.

### 4. Карточка

- [x] Палитра, шрифты, иконки, лицензии.
- [x] Раскладка 1440×1080 (4:3), обложка, чипы, панель, декор.
- [x] Автоподбор кегля, эллипсис, плейсхолдер.
- [x] `bot render --dry-run` → 3 PNG.

### 5. Telegram

- [x] Sender: photo + audio + thumbnail + caption + Odesli.
- [x] Manual handler: file/link, priority, dedup.
- [x] Safe publish, delete raw, ЛС владельцу.
- [x] Test/prod guard, игнор своих постов.

### 6. Планировщик и эксплуатация

- [x] Backfill/steady tick, claim, retry, crash recovery.
- [x] Backup 7, cleanup, `/healthz`.
- [x] Dockerfile, compose, volumes, healthcheck.
- [x] Логи без секретов.

### 7. Гейты

- [x] `ruff check .`
- [x] `mypy .`
- [x] `pytest -q` (538 passed, 4 skipped)
- [x] 3 PNG 1440×1080 verified.
- [ ] Test channel: mp3, flac, link, duplicate, restart, scheduled. **Blocked:** no real tokens/channels.
- [ ] Coverage ≥85% или честный отчёт. **Blocked:** no Spotify credentials/library.
- [ ] Прод: очистить старые посты (или подтвердить повторы), `PROD_ENABLED=true`, один живой пост. **Blocked:** no prod approval/credentials.

### 8. Control bot

- [x] `collections` migration + dynamic poll + bootstrap.
- [x] Playlist URL add/remove/toggle; liked toggle; backfill_pending.
- [x] `CollectionService` dashboard/sync/coverage/pause.
- [x] Rich owner panel + buttons + premium emoji + fallback.
- [x] Wiring into `run_bot`; pause blocks publication.
- [x] Review fixes: revision-checked poll snapshots, claim guard, steady→backfill promotion, per-source errors, pause/send gate, full fallback keyboard, Spotify 2026 `/items`, orphan-source bootstrap cleanup, `aiogram>=3.34`.
- [ ] Live Bot API rich-render/premium-emoji QA (blocked: credentials).

## Инварианты

- Не писать в прод до отмашки.
- Сырое не удалять до успешной публикации.
- Коммиты только явными путями.
- Провал гейта — откат ветки и полный текст ошибки.
- Секреты не в git/образ/логи.
