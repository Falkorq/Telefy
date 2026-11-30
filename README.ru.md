<div align="center">

<p>
  <a href="README.md">English</a> · <b>Русский</b>
</p>

<h1>Telefy</h1>

**Spotify → Telegram. Красиво.**

Плейлисты и «Мне нравится» превращаются в аккуратный канал: одна карточка
1440×1080, один аудиофайл, никакой ручной рутины.

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.34-2CA5E0?style=flat-square&logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white)](docker-compose.yml)
[![Tests](https://img.shields.io/badge/tests-605_passed-2ea44f?style=flat-square)](#тесты)
[![Quality](https://img.shields.io/badge/quality-clean-2ea44f?style=flat-square)](#тесты)
[![License](https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square)](LICENSE)

<img src="docs/preview/card-real.png" alt="Реальная карточка Telefy: I Don't Care — VIOLENT VIRA" width="820" />

<sub>Реальная карточка, отрендеренная Telefy · 1440×1080</sub>

</div>

> [!NOTE]
> Telefy — self-hosted бот для одного владельца и одного канала. Python 3.12,
> aiogram 3, SQLite WAL и Docker. Внешняя база данных и очередь сообщений не нужны.

## Содержание

- [Что умеет](#что-умеет)
- [Панель владельца](#панель-владельца)
- [Как работает матчинг](#как-работает-матчинг)
- [Архитектура](#архитектура)
- [Быстрый старт](#быстрый-старт)
- [Команды](#команды)
- [Настройки](#настройки)
- [Надёжность и безопасность](#надёжность-и-безопасность)
- [Карточка](#карточка)
- [Тесты](#тесты)
- [Структура проекта](#структура-проекта)
- [Лицензия](#лицензия)

## Что умеет

| Возможность | Что даёт |
|---|---|
| **Синхронизация Spotify** | OAuth 2.0 PKCE для плейлистов и «Мне нравится», инкрементальный polling и таблица `track_sources`. |
| **Подбор аудио** | Каскадный матчинг по `INBOX/`, streamrip (Tidal/Qobuz) и yt-dlp: сначала ISRC, затем нормализованные теги, RapidFuzz и длительность. |
| **Ручное подтверждение** | Спорные кандидаты с YouTube не публикуются автоматически. Владелец получает одно ЛС с видео, каналом, длительностями, score и кнопками **Опубликовать / Пропустить**. |
| **Ручные дропы** | Отправь аудиофайл или ссылку Spotify в канал. Telefy опубликует оформленный пост и удалит исходное сообщение только после успешной отправки фото и аудио. |
| **Панель владельца** | Rich-message дашборд в ЛС: плейлисты, «Мне нравится», синк, покрытие, настройки, пауза. |
| **Устойчивость к сбоям** | SQLite WAL, атомарный захват задач, дедупликация по каналу, восстановление после рестарта и 7 ежедневных бэкапов. |
| **Рендер карточек** | Полностью офлайн PNG 1440×1080: Inter, Noto Sans JP, Material Symbols, голубовато-сиреневые блобы и мятная панель. |

## Панель владельца

Открой ЛС с ботом и отправь `/start` (или `/panel`). Панель доступна только
владельцу и использует rich-сообщения Telegram: таблицы, `<tg-button>` и
кастомные эмодзи из `TgAndroidIcons` с fallback на обычные.

- **Вставь ссылку на плейлист** (`open.spotify.com/playlist/...` или
  `spotify:playlist:...`). Telefy сохранит его, поставит в очередь существующие
  треки и продолжит отслеживать добавления. Поддерживаются текущий контракт
  `/playlists/{id}/items` и устаревший `/tracks`.
- **Переключатель «Мне нравится».** При включении добавляются текущие лайки,
  новые отслеживаются дальше.
- **Синк, покрытие, настройки, пауза.** У каждого плейлиста есть кнопки
  включения/выключения и удаления. Удаление плейлиста не удаляет уже
  опубликованные посты.
- **Тест/prod видно, но нельзя переключить из панели.** Для прода всё ещё нужен
  `PROD_ENABLED=true` и рестарт, чтобы случайный тап не отправил пост в прод.

> [!TIP]
> Rich-сообщения требуют локального Bot API сервера из Compose. Если сервер их
> не принимает, панель переключается на обычный текст с inline-кнопками.

## Как работает матчинг

```text
INBOX / indexed  ─┐
streamrip        ─┼─▶ match ─▶ verify ─▶ transcode ─▶ card ─▶ Telegram
yt-dlp + score   ─┘
```

Локальные/индексированные треки и streamrip идут по строгому каскаду: ISRC →
нормализованные теги → RapidFuzz + 3 секунды длительности. С YouTube иначе:
Telefy читает первые `YTDLP_SEARCH_RESULTS` результатов и запрашивает полную
информацию только для первых `YTDLP_FULL_INFO_TOP_N` кандидатов с неизвестной
длительностью, а затем считает:

- сходство названия и артиста/канала;
- диапазон длительности;
- официальные сигналы: `Topic`, VEVO, канал артиста, `Provided to YouTube by`;
- штрафы за версии: cover, live, remix, karaoke, sped up, nightcore, 8D,
  reaction.

Лучший кандидат выше порога скачивается как native `bestaudio`; теги не
обязательны для публикации. `ffprobe` записывает реальный кодек, битрейт,
длительность и частоту дискретизации.

| Итог | Когда | Что происходит |
|---|---|---|
| **Автопубликация** | Кандидат проходит гейты по названию/артисту/длительности и score ≥ 80 | Скачивание, probe, transcode, карточка, пост |
| **Подтверждение владельцем** | Нет подходящего кандидата, но score ≥ 65, совпадение названия ≥ 70, длительность в пределах 20 с | Одно ЛС с кнопками **Опубликовать / Пропустить**; при одобрении скачивается ровно этот URL и всё равно проверяется через ffprobe |
| **Не найдено (`missing`)** | Всё остальное | Причина сохраняется в `match_reports`, задача повторяется с задержкой, трек виден в отчёте покрытия |

Каждая попытка сохраняется в `match_reports` с запросом, источниками, кодом
причины (`no_candidates`, `below_threshold`, `duration_mismatch`,
`download_failed`, `bot_check`, `geo_blocked`, `age_restricted`) и лучшими
кандидатами. Результаты поиска и свежие неудачные исходы кэшируются в
`search_cache` и `match_reports`.

### Надёжность YouTube

- `YTDLP_DURATION_TOLERANCE_S` — только для yt-dlp (по умолчанию 5, диапазон
  3–8). Это максимум, а не замена гейту по названию/артисту.
- В образе есть `yt-dlp[default]` и Deno для EJS challenge scripts.
- `bot doctor` предупреждает, если в cookies нет `LOGIN_INFO`/`SAPISID`
  (частичный экспорт без логина).
- Для датацентровых IP задай резидентный `YTDLP_PROXY`. После подтверждённого
  bot check Telefy ставит yt-dlp на паузу на `YTDLP_BOT_CHECK_COOLDOWN_MIN`,
  а не заваливает очередь запросами.
- Cookies, proxy, поиск, full-info и скачивание идут через один и тот же путь
  провайдера.

## Архитектура

```mermaid
flowchart LR
    subgraph Вход
        SP[Spotify API]
        CH[Пост в канале]
    end

    subgraph Ядро
        POLL[Poller]
        DB[(SQLite WAL)]
        Q[Очередь задач]
        MATCH[Матчер<br/>local · streamrip · yt-dlp]
        REVIEW[Подтверждение владельца]
        RENDER[Transcode + карточка]
    end

    subgraph Выход
        TG[Telegram-канал]
        DM[ЛС владельцу]
    end

    SP --> POLL --> DB
    CH --> DB
    DB --> Q --> MATCH
    MATCH -->|принят| RENDER
    MATCH -->|спорный| REVIEW --> DM
    REVIEW -->|одобрен| RENDER
    RENDER --> TG
```

Публикация устроена просто: одна постоянная очередь, одна захваченная задача на
воркер и строка поста, которая появляется только после того, как Telegram
принял фото и аудио. Если процесс упал между отправками, состояние
восстанавливается из сохранённого `sending`, а не оставляет аудио без поста.

## Быстрый старт

### 1. Что нужно

- Python 3.12 для локальной разработки или Docker + Docker Compose на VPS.
- Telegram-бот и канал, где бот — админ с правами **post** и **delete**.
- Spotify-приложение (`Client ID` + `Client Secret`) с redirect URI из `.env`.
- `api_id` / `api_hash` с [my.telegram.org](https://my.telegram.org) для
  локального Bot API сервера (FLAC и загрузки >20 МБ).

### 2. Настройка

```bash
cp .env.example .env
$EDITOR .env
```

Минимум, что нужно заполнить: доступы Telegram и Spotify, ID владельца и
локальный Bot API:

| Переменная | Зачем |
|---|---|
| `TG_BOT_TOKEN` | Токен бота из `@BotFather` |
| `TG_CHANNEL_ID`, `TG_TEST_CHANNEL_ID` | ID прода и тестового канала |
| `TG_OWNER_ID` | Telegram user ID, которому доступна панель |
| `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` | Доступы Spotify-приложения |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | Доступы локального Bot API |
| `PLAYLIST_IDS` | Опциональные стартовые плейлисты; остальные можно добавить из панели |

Оставь `PROD_ENABLED=false`, пока тестовый канал не будет выглядеть как надо.

### 3. Авторизуй Spotify один раз

```bash
docker compose run --rm bot auth
```

Refresh token хранится в SQLite (`auth`), `.env` — только для начальной настройки.

### 4. Проверь библиотеку

```bash
docker compose run --rm bot coverage --fetch
docker compose run --rm bot backfill --dry-run --limit 3
```

`coverage` показывает процент, разбивку по шагам матчинга, топ пропущенных
треков и метрики `match_reports` (причины, 403/429, задержки поиска и
скачивания). `--csv` пишет `STATE/reports/missing.csv`.

### 5. Запуск

```bash
docker compose up -d
docker compose logs -f bot
curl -fsS http://127.0.0.1:8080/healthz
```

Бот работает через **long polling**, постоянную очередь SQLite, APScheduler и
небольшой health-эндпоинт. Стандартный Compose также поднимает локальный Bot
API (`aiogram/telegram-bot-api`) с общим read-only volume.

## Команды

| Команда | Что делает |
|---|---|
| `bot auth` | Одноразовый Spotify OAuth PKCE; сохраняет токены в SQLite |
| `bot poll` | Один раз забирает плейлисты + «Мне нравится» |
| `bot scan` | Индексирует аудио из `INBOX/` в `files` |
| `bot coverage [--fetch] [--fetch-limit N] [--csv] [--json] [--on-disk]` | Отчёт покрытия + `missing.csv` |
| `bot backfill --dry-run [--limit N]` | Рендерит следующие карточки без отправки |
| `bot render --dry-run [<file\|url>] [--out DIR]` | Рендерит 1 или 3 PNG без Telegram |
| `bot publish --once [--dry-run] [--spotify ID\|URL]` | Публикует одну карточку + аудио |
| `bot doctor` | Проверяет env, папки, шрифты, ffmpeg, yt-dlp, БД, права в канале, диск |
| `bot backup` | Онлайн-бэкап SQLite |
| `bot run` | Long polling + scheduler + health |
| `/start`, `/panel` в ЛС | Rich-дашборд владельца (плейлисты, лайки, синк, пауза) |

Локальная разработка:

```powershell
.venv\Scripts\Activate.ps1
scripts\gates.ps1
```

## Настройки

<details>
<summary><b>Переменные окружения</b></summary>

| Группа | Переменная | По умолчанию | Назначение |
|---|---|---|---|
| Telegram | `TG_BOT_TOKEN` | — | Токен бота |
| Telegram | `TG_CHANNEL_ID` | — | Production-канал |
| Telegram | `TG_TEST_CHANNEL_ID` | — | Тестовый канал |
| Telegram | `TG_OWNER_ID` | — | ID владельца для панели |
| Telegram | `USE_LOCAL_BOT_API` | `true` | Использовать локальный Bot API |
| Telegram | `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | — | Доступы локального Bot API |
| Spotify | `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` | — | Доступы Spotify-приложения |
| Spotify | `SPOTIFY_REDIRECT_URI` | `http://127.0.0.1:8888/callback` | OAuth redirect URI |
| Spotify | `PLAYLIST_IDS` | пусто | Опциональные стартовые плейлисты |
| Расписание | `BACKFILL_INTERVAL_MIN` | `10` | Частота backfill |
| Расписание | `BACKFILL_BATCH_SIZE` | `1` | Треков за один backfill-раунд |
| Расписание | `BACKFILL_ORDER` | `oldest` | `oldest`, `newest` или `playlist` |
| Расписание | `STEADY_INTERVAL_H` | `3` | Частота steady-постов |
| Расписание | `SPOTIFY_POLL_INTERVAL_MIN` | `15` | Частота опроса Spotify |
| Аудио | `AUDIO_PROVIDER_ORDER` | `local,streamrip,ytdlp` | Каскад провайдеров |
| Аудио | `STREAMRIP_CONFIG` | пусто | Конфиг streamrip; пусто — пропуск |
| Аудио | `MAX_UPLOAD_MB` | `2000` | Лимит загрузки |
| Аудио | `KEEP_AUDIO` | `true` | Хранить найденные файлы в библиотеке |
| Аудио | `COVERAGE_TARGET` | `85` | Цель покрытия, процент |
| YouTube | `YTDLP_COOKIES_FILE` | пусто | Файл авторизованных cookies |
| YouTube | `YTDLP_PROXY` | пусто | Опциональный HTTP/SOCKS proxy |
| YouTube | `YTDLP_SEARCH_RESULTS` | `5` | Результатов поиска на запрос |
| YouTube | `YTDLP_FULL_INFO_TOP_N` | `3` | Full-info для треков с неизвестной длительностью |
| YouTube | `YTDLP_MIN_SCORE` | `80` | Порог автопубликации |
| YouTube | `YTDLP_DURATION_TOLERANCE_S` | `5` | Допуск yt-dlp, 3–8 с |
| YouTube | `YTDLP_BOT_CHECK_COOLDOWN_MIN` | `60` | Пауза после подтверждённого bot check |
| YouTube | `YTDLP_SEARCH_CACHE_TTL_H` | `24` | TTL кэша поиска |
| YouTube | `YTDLP_NEGATIVE_CACHE_TTL_H` | `6` | TTL кэша неудачных результатов |
| Runtime | `PROD_ENABLED` | `false` | Тестовый канал, пока явно не включён прод |
| Runtime | `TZ` | `Europe/Moscow` | Часовой пояс scheduler |
| Runtime | `LOG_LEVEL` | `INFO` | Уровень логов |
| Runtime | `ODESLI_ENABLED` | `true` | Поиск platform-links для подписей |

</details>

## Надёжность и безопасность

| Гарантия | Как сделано |
|---|---|
| **Нет дублей** | `posts` уникален по `(channel_id, post_key)`; публикатор проверяет существующий пост до скачивания. |
| **Задачи переживают рестарт** | `BEGIN IMMEDIATE` при захвате, восстановление зависших `processing`, идемпотентное завершение. |
| **Безопасные ручные дропы** | Исходное сообщение удаляется только после успешных фото + аудио. |
| **Восстановление отправки** | `sending` сохраняется после каждого шага Telegram; при старте пост доводится до конца, а не отправляется заново. |
| **Бэкапы** | `STATE/backup/` хранит 7 ежедневных бэкапов SQLite. |
| **Секреты и права** | `.env` не попадает в образ; DB, WAL, SHM и бэкапы получают chmod 0600 на Linux. |
| **Защита прода** | `PROD_ENABLED=false` по умолчанию; переключение требует явного изменения env и рестарта. |

Контейнер бота получает дополнительную группу gid `101` из Compose, чтобы
читать файлы `0640`, которые пишет локальный Bot API для ручных дропов.

## Карточка

- 1440×1080 (4:3), PNG, 2× supersampling.
- Холст `#F9F9FF`, белая поверхность, голубовато-сиреневые блобы, мятная волна.
- Восемь чипов: год, длительность, explicit, качество + тип альбома, номер
  трека, всего треков, диск.
- Inter для латиницы/кириллицы, Noto Sans JP для японского/китайского/корейского
  и Material Symbols Rounded — всё идёт в комплекте с лицензиями, интернет при
  рендере не нужен.
- `bot render --dry-run` проверяет три фикстурные карточки ровно 1440×1080.

## Тесты

| Гейт | Результат |
|---|---|
| `ruff check .` | clean |
| `mypy .` | clean (54 source files) |
| `pytest -q` | **605 passed, 4 skipped** |
| `bot render --dry-run` | 3 PNG проверены на 1440×1080 |

В наборе есть юнит-тесты, end-to-end пайплайн с моками, реальным SQLite и
реальным рендерером карточек, а также скрипты проверки, которые отбрасывают
устаревшие или неправильные превью PNG.

```powershell
.venv\Scripts\Activate.ps1
scripts\gates.ps1
```

## Структура проекта

```text
src/spotify_bot/
├── audio/        провайдеры, скоринг YouTube, ffprobe, transcode
├── card/         layout, палитра, иконки, обложка, рендер
├── control/      backend панели владельца
├── spotify/      OAuth, клиент, poller, matcher, нормализация
├── telegram/     бот, sender, ручной ingest, control UI, health
├── db.py         схема, миграции, очередь, отчёты
├── publish.py    acquire → verify → transcode → card → send
└── scheduler.py  backfill, steady-посты, cleanup, recovery

tests/            unit + mocked end-to-end
docs/preview/     превью карточки для README
scripts/          скрипты проверки и бенчмарки
```

## Лицензия

<div align="center">

MIT © 2026 Yui

</div>
