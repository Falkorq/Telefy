# Отчёт: Spotify → Telegram, v3

**Ветка:** `main` (рабочая ветка `telefy-control`)  
**Последний код-коммит:** `2617eb4` (v3.1 control panel + review fixes)  
**Репозиторий:** `F:\projects\bots\spotify-bot-v3`

## Автоматические гейты

- `ruff check .` — clean.
- `mypy .` - clean (51 source files).
- `pytest -q` - **537 passed, 4 skipped**.
- `python -m spotify_bot render --dry-run --out STATE/preview` — 3 PNG, проверены 1440×1080.
- `scripts/gates.ps1` / `scripts/gates.sh` — exit 0 (из активированного `.venv`).

3 PNG:

- `STATE/preview/card-01-normal.png`
- `STATE/preview/card-02-long-title.png`
- `STATE/preview/card-03-no-cover.png`

Запуск:

```powershell
.venv\Scripts\Activate.ps1
scripts\gates.ps1
```

или:

```bash
source .venv/bin/activate
bash scripts/gates.sh
```

## Control panel

- Same Telefy bot, owner-only DM; `/start` / `/panel`.
- Dynamic `collections` table (liked + playlist), `backfill_pending`.
- Playlist link → stored + backfilled; new tracks tracked; liked toggle; sync;
  coverage; pause; per-playlist enable/remove.
- Rich `sendRichMessage` dashboard with `<tg-button>` actions and premium emoji
  from `TgAndroidIcons`; fallback to plain text + inline keyboard.
- `PROD_ENABLED` remains a restart/env decision; the panel only shows it.

### Review fixes

- Poll reads whole collections into memory and commits one revision-checked
  snapshot; a disable/remove/re-enable during a slow Spotify fetch cannot be
  undone, and a failed page keeps the previous source set.
- Pause is checked before every claim and serialized with the first Telegram
  send; a job stopped before sending returns to `pending` without an error or a
  cadence shift.
- Pending `steady` jobs are promoted to `backfill` when their track joins a new
  backfill source; disabled/removed sources cannot be claimed.
- Partial source failures are reported per collection (`SyncSummary.errors`) and
  rendered on the dashboard; adding a playlist still succeeds if its first sync
  fails, with a clear notice.
- Rich-button and inline-keyboard actions come from one list, including
  per-playlist rows; a custom-emoji rejection retries rich HTML without
  `<tg-emoji>` before the plain-text fallback.
- Spotify February 2026 Development Mode is supported (`/playlists/{id}/items`,
  `items`/`item`, content-access check), with a fallback to `/tracks`.
- Bootstrap removes Spotify sources that have no collection row; `aiogram` is
  pinned to `>=3.34` for `InputRichMessage`.

## Что не прогнано (честно)

- **Живой тест-канал:** не прогнан — нет реальных `TG_BOT_TOKEN`/каналов.
  Тестовых `message_id` нет, в прод ничего не постилось.
- **Coverage на реальной библиотеке:** не измерен — нет Spotify credentials.
  `STATE/reports/missing.csv` не сгенерирован; CLI/CSV готовы, колонки в
  `docs/superpowers/specs/2026-11-29-spotify-bot-design.md` §7.6.
- **Docker:** `docker build` / `docker compose up` не запускались (нет daemon).
  Compose/YAML проверены статически; образ `aiogram/telegram-bot-api:latest`
  и uid/gid 101 сверены с Docker Hub/официальным README.
- **FLAC-транскод:** проверен синтетическим fixture; реальный FLAC — в live
  чеклисте.
- **Прод:** `PROD_ENABLED=false`; отмашки/постинга не было.
- **Rich-панель:** проверена unit/integration-тестами с fake Bot API; живой
  рендер rich messages и premium emoji — в live-чеклисте.

## Следующие шаги

1. Заполнить `.env` реальными токенами/каналами, `TELEGRAM_API_ID/HASH`.
2. `bot auth`; `bot coverage --fetch`; `bot backfill --dry-run --limit 3`.
3. Прогнать тест-канал по `docs/RUNBOOK.md`: mp3, flac, Spotify-ссылка, дубль,
   рестарт, scheduled backfill/steady.
4. Проверить Docker/local Bot API на VPS, `/healthz`, бэкап.
5. Очистить старые посты прода (или подтвердить повторы), `PROD_ENABLED=true`,
   один живой пост после отмашки.

## Rulings (приняты по ходу)

- **Frozen dataclasses остаются.** Тесты используют `dataclasses.replace`; цена — правки двух тестовых сниппетов.
- **`CardData` экспортируется из `card.layout`.** Цена — фиксированный import path.
- **`track_sources` глобальный, `jobs`/`posts` per-channel.** Цена — если источники когда-то разойдутся по каналам, нужна схема per-channel.
- **Параллелизация через отдельные worktree.** Цена — merge/rework при пересечении файлов; конфликтов не осталось.
- **Version tokens (`live/acoustic/extended/remix/instrumental`) должны совпадать.** Цена — можно пропустить легитимную альтернативную версию, зато не публикуется чужая.
- **Task 9: `await ensure_playable_audio`, финальный файл в `INBOX`/`files`.** Цена — план/тесты пришлось синхронизировать.
- **Streamrip только через `STREAMRIP_CONFIG`.** Env-креды Tidal/Qobuz/Deezer не используются; цена — env-only настройка не работает, Tidal требует `rip config`.
- **Local Bot API — `aiogram/telegram-bot-api:latest`, uid/gid 101, read-only volume.** Цена — Docker runtime здесь не проверен.
- **Control panel — тот же бот, owner DM; rich messages с fallback.** Цена — rich-render проверен только фейками, не живым Bot API.
- **Динамические collections: DB authoritative, env seed один раз; новое — backfill, дальше steady.** Цена — удалённый плейлист остаётся выключенной строкой, не удаляется из истории.

## Известные остаточные окна

Гарантия at-most-once не абсолютна: краш между принятием Telegram аудио/фото и
коммитом `sending:<job>`-состояния, неоднозначные сетевые ретраи и тик
планировщика, уже летящий во время `publish --once`, могут дать редкий дубль.
Это задокументировано в `final-fix-report.md`; без idempotency key на стороне
Telegram окно полностью не закрывается.

Остальные отложенные minor-находки финального review не блокируют дефолтный
путь; они перечислены в `.superpowers/sdd/2026-11-29-spotify-bot/`.
