# Дизайн: Spotify → Telegram-канал, v3

Дата: 2026-11-29  
Статус: на утверждение  
Источник истины: старый бриф «Spotify → канал» + решение владельца от 2026-11-29  
Репозиторий: `F:\projects\bots\spotify-bot-v3`, ветка `spotify-bot-v3`

## 1. Что строим и зачем

Личный Telegram-канал, который сам наполняется треками из Spotify: плейлисты по `PLAYLIST_IDS` и «Мне нравится» через `GET /me/tracks`. Бот сам находит аудио, проверяет совпадение, рисует карточку 1440×1080 (4:3), публикует фото + аудио и ведёт отчёт покрытия. Дополнительно в канал можно вручную кинуть файл или ссылку Spotify — это не заменяет автопостинг, а ставит трек в ту же очередь с высоким приоритетом.

Почему так: канал должен жить без ручных папок, SSH и «закинул файл — оформил». Старый бриф с OAuth, плейлистами, backfill/steady и `bot coverage` — основной. Новый push-бриф заменил идею на ручной ингест; он используется только как источник улучшений: точная карточка, тест-канал, дедуп, безопасная публикация, локальный Bot API как опция.

Успех:

- coverage на реальной библиотеке измерен, а не угадан; целевой порог 85%.
- backfill публикует backlog каждые 10 минут, steady — по одному треку каждые 3 часа.
- ручной дроп в тест-канал превращается в фото + аудио примерно за 30 секунд.
- повторный запуск и рестарт не плодят дубли.
- в прод ничего не уходит до `PROD_ENABLED=true` и отдельной отмашки.

## 2. Границы

### Goals

- OAuth 2.0 PKCE, user-token, scopes `user-library-read`, `playlist-read-private`, `playlist-read-collaborative`.
- Плейлисты по ID и liked songs; пагинация, обновление токена, устойчивость к 429.
- Каскад матчинга: ISRC → нормализованные artist+title → RapidFuzz + длительность → `missing.csv`.
- `bot coverage`: процент, разбивка по шагам, топ-20 непокрытых, CSV.
- Аудио: цепочка провайдеров local → Tidal/Qobuz → yt-dlp/YouTube → missing.
- Карточка 1440×1080 PNG (4:3, горизонтальная — Telegram меньше режет превью) по палитре и макету, с визуальным языком `ref.png`.
- Публикация: `sendPhoto` + `sendAudio` реплаем, корректные теги и thumbnail.
- Ручные дропы: файл, документ с аудио, текстовая ссылка Spotify, файл + ссылка в caption.
- Дедуп по `spotify_id` и `file_unique_id`, переживающий рестарты.
- SQLite WAL, ежедневный бэкап, 7 копий, `/healthz`.
- Docker Compose, `restart: unless-stopped`, логи в stdout.

### Non-goals

- Мультипользовательский сервис, веб-UI, SaaS, биллинг.
- Скачивание через DRM Spotify или обход DRM.
- Загрузка треков в Spotify, Apple Music, YouTube Music.
- Гарантия 100% coverage: непокрытые идут в `missing.csv`.
- Удаление уже опубликованных постов при удалении трека из плейлиста.
- Крон на хосте: расписание внутри процесса через APScheduler.

### Anti-goals

- Пост без подтверждённого аудио и метаданных.
- Дубль после рестарта, переиндексации или повторного `channel_post`.
- Потеря сырого ручного поста при ошибке публикации.
- Секреты в образе, git или логах.
- Пост в прод-канал без явной отмашки.
- Тихая ошибка: владелец должен получить ЛС с причиной.

## 3. Ограничения

- Python 3.12, aiogram 3, httpx, Pillow, mutagen, rapidfuzz, APScheduler, SQLite WAL.
- VPS Ubuntu 24.04, 1 vCPU / 1 ГБ RAM. Для yt-dlp/ffmpeg рекомендуется 1 ГБ swap; `bot doctor` предупреждает о нехватке диска.
- Telegram `sendAudio` принимает только `.mp3` и `.m4a`. FLAC/opus/ogg перед отправкой транскодируются.
- Публичный Bot API: скачивание ботом ~20 МБ, отправка 50 МБ. Локальный Bot API (`--local`): скачивание без лимита, отправка до 2 ГБ. Для ручных FLAC-дропов локальный сервер обязателен; по умолчанию `USE_LOCAL_BOT_API=true`. Нужны `TELEGRAM_API_ID`/`TELEGRAM_API_HASH` и общий volume.
- Spotify API: OAuth PKCE, refresh-token, rate limit 429 с `Retry-After`.
- Рендер без интернета: шрифты и иконки лежат в `FONTS/`, лицензии рядом.
- Секреты только в `.env` или в примонтированных secret-файлах, не в образе и не в git.
- Таймзона `Europe/Moscow`, логи в stdout.

## 4. Рассмотренные подходы

### 4.1 Продуктовая модель

- **A. Только pull (старый бриф).** Бот сам тянет Spotify и публикует. Плюс: канал живёт без рук. Минус: нет быстрого способа добавить трек вне плейлиста.
- **B. Только push (новый бриф).** Бот ждёт `channel_post`. Плюс: полный контроль. Минус: это ручной ингест, а не автопостинг; OAuth, плейлисты, backfill и coverage выброшены.
- **C. Гибрид (выбран).** Pull — основа, ручной дроп — дополнительный вход в ту же очередь. Плюс: автономность и быстрый ручной долив. Минус: больше путей и дедупа; закрывается единой таблицей `posts` и `manual_ingest`.

### 4.2 Источник аудио

- **A. Только YouTube (yt-dlp/spotDL).** Бесплатно, без аккаунта. Минус: 128 kbps для обычных, 256 kbps для YouTube Music Premium; на datacenter IP частые 403/бот-проверки; нужен Deno/JS runtime.
- **B. Только Tidal/Qobuz (streamrip).** FLAC/hi-res, стабильно. Минус: нужен premium-аккаунт; нет бесплатного fallback.
- **C. Цепочка провайдеров (выбран).** `local INBOX → Tidal/Qobuz (если настроен) → yt-dlp/YouTube → missing.csv`. Плюс: лучший coverage, работает без платного аккаунта, можно добавить Tidal позже. Минус: больше кода и проверок; качество YouTube не гарантировано.

### 4.3 Bot API

- **A. Публичный + транскод.** Один сервис, скачивание ~20 МБ, отправка 50 МБ, всё не-MP3/M4A перекодируется в M4A AAC 320. Плюс: проще деплой. Минус: ручной FLAC >20 МБ не скачать.
- **B. Локальный Bot API (выбран для гибрида).** Скачивание без лимита, отправка до 2 ГБ, отдельный сервис `telegram-bot-api`, `api_id`/`api_hash`, общий volume. Плюс: FLAC и большие файлы. Минус: второй сервис и credentials. `USE_LOCAL_BOT_API=true` по умолчанию; `false` — публичный fallback с лимитом 20 МБ на ручной файл.

### 4.4 Порядок публикации

- **A. Удалить сырое → фото → аудио.** Риск: аудио падает, сырое уже удалено, фото висит.
- **B. Подготовить → фото → аудио → удалить сырое (выбран).** При ошибке удаляем частичный пост и оставляем сырое. Это точнее соответствует «в канал ничего не постится при ошибке».

### 4.5 Панель карточки

- **A. Статичное «Избранное · трек №42».** Неправда для плейлистов и ручных дропов.
- **B. Реальный источник и позиция (выбран).** Liked Songs → «Избранное», плейлист → его имя, ручной дроп → «Из канала». Номер — позиция в источнике; для ручного — сквозной номер поста.

## 5. Архитектура

```
APScheduler
  ├─ poll_spotify      → tracks / track_sources
  ├─ publish_tick      → jobs → audio_acquire → card → telegram
  ├─ backup_tick       → STATE/backup/
  └─ cleanup_tick      → tmp / старые карточки / просроченные джобы

channel_post (aiogram 3)
  └─ manual_ingest → INBOX + jobs(priority=100) → publish
```

Компоненты:

- `spotify/` — OAuth, клиент API, пагинация, нормализация, матчинг.
- `audio/` — анализ файла, провайдеры, скачивание, проверка, транскод, `files`.
- `card/` — палитра, шрифты, иконки, раскладка, рендер PNG.
- `telegram/` — long polling, handlers, downloader, sender, health.
- `queue/` — SQLite-очередь, claim, retry, приоритеты.
- `coverage/` — отчёт и CSV.
- `scheduler/` — APScheduler-тики, состояние в SQLite.
- `cli/` — `bot ...`.

Поток scheduled:

1. `poll_spotify` обновляет `tracks` и `track_sources`.
2. `publish_tick` выбирает следующий pending job.
3. `audio_acquire` ищет файл в `files`; если нет — провайдеры.
4. Файл анализируется и проверяется каскадом.
5. `card_renderer` рисует PNG.
6. `telegram_sender` публикует фото + аудио.
7. `posts` фиксирует `spotify_id`, `file_unique_id`, message_id, channel_id.

Поток manual:

1. Handler принимает `channel_post` только из активного канала.
2. Скачивает файл или резолвит Spotify-ссылку.
3. Пишет `manual_ingest` по `file_unique_id`/`update_id`.
4. Ставит job с приоритетом 100 (или отвечает «уже было»).
5. После успешной публикации удаляет сырой пост; при ошибке оставляет.

## 6. Данные

SQLite, WAL, `busy_timeout=5000`, `foreign_keys=ON`. Миграции — версионированные, только аддитивные.

```
schema_version(version INTEGER PK, applied_at TEXT)

tracks(
  spotify_id TEXT PK,
  isrc TEXT,
  title TEXT NOT NULL,
  artist TEXT NOT NULL,
  album TEXT,
  year INTEGER,
  duration_ms INTEGER,
  explicit INTEGER NOT NULL DEFAULT 0,
  cover_url TEXT,
  spotify_url TEXT,
  track_number INTEGER,
  disc_number INTEGER,
  album_type TEXT,
  total_tracks INTEGER,
  added_at TEXT,
  primary_source_id INTEGER
)

track_sources(
  id INTEGER PK,
  spotify_id TEXT NOT NULL REFERENCES tracks(spotify_id) ON DELETE CASCADE,
  collection_type TEXT NOT NULL,        -- liked | playlist | manual
  collection_id TEXT,                   -- playlist id / liked / channel
  collection_name TEXT NOT NULL,
  position INTEGER,                     -- 1-based позиция в источнике
  added_at TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(spotify_id, collection_type, collection_id)
)

files(
  path TEXT PK,
  matched_spotify_id TEXT REFERENCES tracks(spotify_id),
  isrc TEXT,
  title TEXT,
  artist TEXT,
  duration_s REAL,
  codec TEXT,
  bitrate INTEGER,
  size INTEGER,
  source TEXT,                          -- local | streamrip | ytdlp | manual
  created_at TEXT NOT NULL,
  deleted_at TEXT                       -- файл удалён, строка остаётся для coverage
)

jobs(
  id INTEGER PK,
  channel_id INTEGER NOT NULL,
  spotify_id TEXT REFERENCES tracks(spotify_id),
  file_path TEXT,
  file_unique_id TEXT,
  kind TEXT NOT NULL,                   -- backfill | steady | manual
  priority INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,                 -- pending | processing | missing | failed | cancelled | done
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  order_key INTEGER NOT NULL DEFAULT 0, -- порядок backfill: oldest/newest/playlist
  raw_chat_id INTEGER,                  -- для удаления сырого manual-поста
  raw_message_id INTEGER,
  available_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(channel_id, spotify_id),
  UNIQUE(channel_id, file_unique_id)
)

posts(
  channel_id INTEGER NOT NULL,
  post_key TEXT NOT NULL,               -- spotify:<id> | file:<unique_id>
  spotify_id TEXT,
  file_unique_id TEXT,
  card_path TEXT,
  photo_message_id INTEGER,
  audio_message_id INTEGER,
  posted_at TEXT NOT NULL,
  PRIMARY KEY(channel_id, post_key)
)

manual_ingest(
  ingest_key TEXT PK,                   -- <channel_id>:<message_id>
  channel_id INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  update_id INTEGER,
  file_unique_id TEXT,
  spotify_id TEXT,
  raw_chat_id INTEGER,
  raw_message_id INTEGER,
  status TEXT NOT NULL,                 -- queued | posted | duplicate | failed
  created_at TEXT NOT NULL,
  UNIQUE(channel_id, message_id)
)

auth(
  key TEXT PK,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
)

runtime_state(
  key TEXT PK,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
)
```

Индексы: `track_sources(spotify_id)`, `track_sources(active)`, `files(matched_spotify_id)`, `jobs(channel_id, status, priority, order_key, available_at)`, `posts(channel_id, spotify_id)`, `posts(channel_id, file_unique_id)`.

Ключевые ограничения:

- `posts` уникален по `(channel_id, post_key)`; частичные уникальные индексы по `(channel_id, spotify_id)` и `(channel_id, file_unique_id)` где не NULL.
- `manual_ingest` уникален по `(channel_id, message_id)`; повторный апдейт не создаёт job. Дубль того же файла в новом посте ловится по `posts.file_unique_id`, а не по ingest-таблице, чтобы ответить «уже было».
- `jobs` уникален по `(channel_id, spotify_id)` и `(channel_id, file_unique_id)` где не NULL; manual может поднять приоритет существующего. Это не даёт двум manual-джобам одного файла обогнать друг друга.
- Дедуп и история — per-channel: тестовые посты не расходуют треки прод-канала.
- `track_sources` хранит все источники; `tracks.primary_source_id` — выбранный для карточки.

## 7. Spotify

### 7.1 Авторизация

- OAuth 2.0 Authorization Code with PKCE, scopes: `user-library-read`, `playlist-read-private`, `playlist-read-collaborative`.
- `bot auth` — одноразовый CLI: генерирует `code_verifier`/`code_challenge`, печатает URL, принимает вставленный redirect URL или `code`, меняет на access/refresh token, сохраняет в `auth` (0600 на файл БД).
- `SPOTIFY_REDIRECT_URI` должен быть добавлен в Spotify Dashboard; по умолчанию `http://127.0.0.1:8888/callback`. Ручной ввод кода работает на headless VPS без открытия порта.
- Refresh-token хранится в SQLite; `SPOTIFY_REFRESH_TOKEN` из `.env` используется только как bootstrap, если в БД пусто.
- Перед запросом: если access token истёк — refresh; если Spotify вернул новый refresh token — обновить БД.
- Ошибка refresh: job не публикует, владельцу ЛС, `runtime_state.spotify_auth_error`.

### 7.2 Polling

- При старте и далее каждые `SPOTIFY_POLL_INTERVAL_MIN=15` минут.
- `/me/tracks` — пагинация по 50; `PLAYLIST_IDS` — каждый плейлист по 100.
- Для каждого трека: upsert `tracks`; upsert `track_sources` с `position` (1-based) и `added_at`.
- Источники, которых больше нет в ответе, помечаются `active=0`; уже опубликованные треки не удаляются.
- `primary_source_id`: manual > liked > playlist (первый по `added_at`). Если трек уже имеет primary, не перезаписывать без причины.
- Enqueue: после upsert для каждого активного трека без `posts` в активном канале и без активного job создать job:
  - если `initial_sync_completed:<channel_id>` = false → `kind='backfill'`;
  - иначе → `kind='steady'`.
  - `order_key` — по `BACKFILL_ORDER` (oldest/newest/playlist).
  - После успешной транзакции выставить `initial_sync_completed:<channel_id>` = true. Повторный poll идемпотентен.
- Если у трека все источники `active=0` и он ещё не опубликован — pending scheduled job переводится в `cancelled`; manual jobs не отменяются.
- 429: `Retry-After`, экспоненциальный backoff, максимум 5 попыток; ошибка в лог и ЛС, если polling не восстановился.

### 7.3 Метаданные

- `name`, `artists[].name` (join `, `), `album.name`, `album.release_date` → год, `duration_ms`, `explicit`, `external_ids.isrc`, `external_urls.spotify`, `track_number`, `disc_number`, `album.album_type`, `album.total_tracks`, `album.images[0]`.
- Обложка: `images[0]` (640px+); кэш `STATE/cache/covers/<spotify_id>.jpg`; если нет — встроенная обложка файла; если нет — плейсхолдер.
- Apple Music / YouTube Music: через Odesli (`https://api.song.link/v1-alpha.1/links?url=<spotify_url>`), только реальные ссылки; если Odesli недоступен — только Spotify, без выдуманных URL.

### 7.4 Нормализация

- lowercase + `unidecode`.
- Удалить `feat.`, `ft.`, `featuring`, `remaster`, `remastered`, `radio edit`, `(Radio Edit)`, пунктуацию, лишние пробелы, диакритику.
- Не удалять номер версии, если он различает треки (`live`, `acoustic`, `extended`), но учитывать в fuzzy-скоре как штраф.

### 7.5 Каскад матчинга

Для каждого Spotify-трека и каждого кандидата-файла:

1. **ISRC exact.** ID3 `TSRC`, Vorbis `ISRC`, MP4 `----:com.apple.iTunes:ISRC`; нормализовать (upper, без пробелов). Совпадение — match.
2. **Normalized.** `normalize(artist) == normalize(file_artist)` и `normalize(title) == normalize(file_title)`. Если артистов несколько — сравнить множество/пересечение.
3. **Fuzzy.** `rapidfuzz.fuzz.token_set_ratio(norm_artist + " " + norm_title, ...) >= 90` **и** `abs(file_duration - spotify_duration) <= 3s`.
4. **Manual.** Нет match → `missing.csv`; для ручного дропа допускается пост по тегам с пометкой «без Spotify».

Матчинг возвращает `MatchResult(step, score, duration_diff, file_path)`. Для скачанного кандидата проверка обязательна: неправильная версия (live/remix) отбрасывается.

### 7.6 Coverage

`bot coverage` считает по активным `track_sources`:

- всего уникальных Spotify-треков;
- покрыто (есть файл, match step 1/2/3) и процент;
- разбивка по шагам;
- опубликовано / не опубликовано;
- топ-20 непокрытых;
- `--csv` → `STATE/reports/missing.csv`.
- `--fetch` — сначала попытаться добрать missing через провайдеры (с rate limit), потом отчёт. `--fetch-limit N` — сколько попыток за запуск, default 20, `0` = все.
- `--on-disk` — считать только файлы, которые сейчас на диске; по умолчанию coverage историческая: строка `files` с `matched_spotify_id` считается покрытием, даже если `deleted_at` заполнен.
- `COVERAGE_TARGET=85`; CLI печатает «цель достигнута/не достигнута», но не врёт и не округляет вверх.

`missing.csv`:

```
spotify_id,isrc,title,artist,album,year,duration_ms,spotify_url,reason,top_candidate_path,top_candidate_score,duration_diff_s,updated_at
```

## 8. Аудио

### 8.1 Провайдеры

Интерфейс:

```python
class AudioProvider(Protocol):
    name: str
    async def acquire(self, track: Track) -> Path | None: ...
```

Порядок `AUDIO_PROVIDER_ORDER=local,streamrip,ytdlp`:

1. **Local.** Сканирует `INBOX/` и `files`; если файл уже есть и матчится — использовать. Новые файлы индексируются `bot scan`.
2. **Streamrip (Tidal/Qobuz/Deezer).** Опционален. Если задан `STREAMRIP_CONFIG` — подготовленный `rip config`/`rip config --tidal` файл (0600, не в git/образе), вызывается `rip --config <path>` с таймаутом, результат проверяется. Tidal/Qobuz требуют premium; без конфига провайдер пропускается. Env-креды Tidal/Qobuz/Deezer не используются.
3. **yt-dlp (YouTube/YouTube Music).** `ytsearch1:<artist> - <title>`, `--no-playlist`, bestaudio, cookies из `YTDLP_COOKIES_FILE` (опционально), Deno/JS runtime. Скачанный кандидат проверяется по длительности и fuzzy; при несовпадении — следующий кандидат/провайдер.
4. **Missing.** Ни один провайдер не дал валидный файл → `missing.csv`, job `missing`, ежедневный retry.

Секреты `STREAMRIP_CONFIG`/yt-dlp cookies — только secret-файлы (0600)/`.env`, не в образ и не в git.

### 8.2 Анализ файла

- `mutagen` — теги; `ffprobe` — duration, codec, bitrate, size.
- Поддержка: mp3, flac, m4a, opus, ogg.
- ISRC: ID3 `TSRC`, Vorbis `ISRC`, MP4 `----:com.apple.iTunes:ISRC`.
- Если тегов нет — filename как fallback, но match step 1/2 может не сработать; файл всё равно в `files` и `missing.csv`.

### 8.3 Транскод и лимиты

- `sendAudio` только MP3/M4A.
- Если исходник MP3 ≥192 kbps или M4A/AAC ≥192 kbps — оставить, только перетегировать.
- Иначе — `ffmpeg -vn -c:a aac -b:a 320k -movflags +faststart` → `.m4a`.
- `MAX_UPLOAD_MB=2000` при локальном Bot API; при публичном fallback — 50 МБ на отправку и 20 МБ на скачивание. Если результат > лимита — понизить битрейт 256/192/128; если всё ещё больше — failed + ЛС.
- `performer`, `title`, `album`, `date`, ISRC — из Spotify; `duration` — параметр `sendAudio` из Spotify.
- Thumbnail: 320×320 JPEG <200 KB из обложки.
- `KEEP_AUDIO=true`: финальный файл остаётся в `INBOX/` для coverage и повторного рендера. Если false — файл удаляется после поста, строка `files` остаётся с `deleted_at`, coverage историческая. `bot doctor` предупреждает, если диск <2 ГБ.

### 8.4 Ручной файл

- Скачивается в `INBOX/<file_unique_id>.<ext>`.
- Если в caption есть Spotify-ссылка — она приоритетна; файл проверяется по длительности (≤3 с). При сильном расхождении — не публиковать, ЛС, `missing.csv`.
- Без ссылки — каскад по тегам. Нет Spotify — пост по тегам с пометкой «без Spotify» (только manual), `missing.csv`.
- Файл больше лимита — ничего не публиковать, ЛС, сырой пост оставить.

## 9. Карточка

### 9.1 Визуальный язык `ref.png`

`ref.png` — профильная карточка `yui / falkorq` (приложена в чате 2026-11-29). Берём из неё язык, не контент:

- белая поверхность на очень светлом фоне;
- большой радиус, тонкая обводка, без теней;
- перивинкловые блобы/цветы и мягкие спаркли по краям;
- пилюли/чипы с иконками;
- нижняя панель с метаданными и мелкий футер;
- крупная жирная типографика, много воздуха.

`ref.png` положить в `docs/ref.png` (или `FONTS/ref.png`); рендер от него не зависит, это референс.

Рабочий макет: `docs/preview/card-mockup.png` (1440×1080, 4:3). Обложка в макете — сгенерированная заглушка, иконки чипов нарисованы вручную; в продукте — альбомная обложка и Material Symbols Rounded.

### 9.2 Холст и палитра

- PNG 1440×1080 (4:3), RGB, sRGB. Горизонтальный формат выбран владельцем: вертикальные 4:5/9:16 Telegram может обрезать в превью.
- Фон: `#F9F9FF`; допустим очень мягкий радиальный оттенок `#F0F3FF` в углах, без теней.
- Белая поверхность карточки: `#FFFFFF`, inset 24 px, radius 48, border 1 px `#B6C8E5`. Это соответствует белому полотну на референсе.
- Тональная подложка: `#F0F3FF`.
- Чип: `#EDF1FB`.
- Primary: `#2060A4`.
- Заголовок: `#183355`.
- Mint: `#D0F8E0`.
- Periwinkle: `#C9DEFF`.
- Вторичный текст: `#6B7A91`.

### 9.3 Раскладка

Ориентиры (можно тюнить ±8 px при сохранении пропорций):

```
canvas 1440×1080 (4:3)
card: x=24 y=24 w=1392 h=1032 r=48 border #B6C8E5
content: x=80, right=1360
cover: x=80 y=104 520×520 r=32
  white matte 6 px + border #B6C8E5 1 px
  soft periwinkle halo behind cover, opacity ~12%
eyebrow: x=648 y=100, 26 px #2060A4, "сейчас играет"
title: x=648 y=152 w=712, 64 px bold #183355, max 2 lines
artist/album: x=648 y≈300, 40 px #6B7A91, 1 line ellipsis
chips under cover: x=80 y=680, h=54, gap=10, r=999, bg #EDF1FB
  year | duration | explicit | quality
chips right: x=648, first row y=artist_bottom+48, second row y=first+64
  album type | track N
  total tracks | disc N
panel: x=80 y=780 w=1280 h=120 r=28 bg #D0F8E0
  left: icon 40 px + source 34 px #183355
  right: "трек №N" 30 px #2060A4
footer: x=80 y=1000, 28 px #6B7A91, "yui.fm"
  right: @yunakiya 24 px (как на референсе)
```

- Обложка 520², radius 32, crop square, LANCZOS, supersampling для скругления.
- Заголовок: 64 px bold; если не влезает в 2 строки — 58/52/48/44 px; после 44 px — эллипсис. Максимум 2 строки. При ширине 712 px большинство названий влезает в 64 px.
- Артист · Альбом: 40 px; если не влезает — 36/34/32 px, одна строка, эллипсис. Артисты join `, `.
- Чипы, 8 штук в двух группах:
  - под обложкой — факты трека: год (calendar), длительность (schedule), `explicit` (только если true), качество (`AAC 320`/`MP3 320` из `files`);
  - справа под артистом — факты альбома: тип (`Альбом`/`Сингл`/`EP`/`Сборник`), `трек N`, `N треков`, `диск N`.
  - Текст 26 px, иконка 26 px, паддинги 18/8, gap 10; если данных нет — чип не рисуется, ряд перестраивается. `диск N` показывается, если `disc_number` есть; для синглов можно скрыть конфигом.
- Панель: слева `♥ Избранное` / `♫ <playlist>` / `↓ Из канала`, справа `трек №N`. Иконка Material Symbols, цвет primary; текст #183355; длинное имя плейлиста — 30 px/эллипсис. Разделение на две стороны использует широкую панель; в ASCII-брифе это была одна строка, здесь — визуальная адаптация.
- Футер: `yui.fm` 28 px слева; `@yunakiya` 24 px справа, как на референсе. Если владелец захочет строго по старому брифу — оставить только `yui.fm`.
- Декор: мятная волна внизу слева (тонкая, за футером), перивинкловый блоб-цветок сверху справа, полупрозрачные, за текстом; мягкие спаркли. Не перекрывать текст и чипы.
- Никаких drop-shadow; глубина — только тональные поверхности и 1 px обводка.

### 9.4 Шрифты и иконки

- Inter 700/500/400 (кириллица) или Roboto Flex; статические TTF, чтобы Pillow не зависел от variable-font API.
- Material Symbols Rounded: иконки `favorite`, `queue_music`, `download`, `calendar_today`, `schedule`, `explicit`, `album`, `music_note`, `graphic_eq`, `location_on` (если нужно). Пререндер в PNG 2×/3× на этапе сборки, в рантайме без интернета.
- Лицензии: Inter OFL, Material Symbols Apache 2.0 — в `FONTS/LICENSES/`.
- `FONTS/` монтируется read-only; шрифты также пекутся в образ как fallback.

### 9.5 Кэш и отказоустойчивость

- Карточка `STATE/cards/<post_key>.png`; пересоздаётся при изменении метаданных/обложки.
- Нет обложки Spotify → встроенная обложка файла → плейсхолдер `#F0F3FF` с иконкой music_note.
- Ошибка рендера → job failed, ЛС, в канал ничего.
- `bot render --dry-run` без аргументов рисует 3 PNG: обычный трек, длинное название, без обложки/explicit. С файлом/URL — карточку и 2 варианта (длинное название, без обложки).

## 10. Публикация

### 10.1 Caption

```
Название — Артист
Альбом · 2024 · 3:42

Spotify · Apple Music · YouTube Music
```

- HTML-ссылки `parse_mode=HTML`; текст экранировать.
- Ссылки только реальные: Odesli; отсутствующие платформы не выводить. Если Odesli нет — только Spotify.
- Нет Spotify (только manual): строка `без Spotify`, ссылок нет.
- В конце caption — невидимый маркер `\u2063` для игнора собственных постов; плюс проверка `via_bot`/`from`.

### 10.2 Порядок

1. Подготовить карточку и аудио, проверить размеры и теги.
2. `sendPhoto` (card + caption).
3. `sendAudio` reply на фото: `performer`, `title`, `duration` из Spotify, `thumbnail` — обложка 320×320 JPEG.
4. Только после успеха — `deleteMessage` сырого ручного поста.
5. Записать `posts` (photo/audio message_id, channel_id, posted_at).
6. ЛС владельцу: «готово + ссылка» (`t.me/c/...` или `t.me/<username>/...`).

Ошибки:

- `sendPhoto` упал → ничего не опубликовано, сырое остаётся, ЛС.
- `sendAudio` упал после фото → удалить фото, сырое оставить, ЛС. Если удалить фото не удалось — ЛС с id, чтобы владелец убрал вручную.
- `deleteMessage` сырого упал после успеха → пост остаётся, ЛС с предупреждением; job done.
- 429/5xx — retry с backoff; после исчерпания — ошибка по правилам выше.

### 10.3 Тест и прод

- `PROD_ENABLED=false` по умолчанию: активный канал = `TG_TEST_CHANNEL_ID`; прод-канал игнорируется.
- `PROD_ENABLED=true`: активный канал = `TG_CHANNEL_ID`; тест-канал игнорируется, пока флаг не вернут.
- Планировщик и ручные дропы работают только с активным каналом.
- Дедуп per-channel: тестовые посты не расходуют треки прод-канала. У прод-канала своя история `posts`/`jobs`.
- Прод-канал уже содержит старые посты. Они не засеваются: бот начинает новый архив. Перед запуском старые посты удалить/очистить, иначе возможны повторы; это осознанное решение владельца.
- После отмашки: `PROD_ENABLED=true`, рестарт, `bot publish --once` (опционально `--spotify <id|url>`) — один живой пост. Дальше планировщик.
- Бот должен быть админом активного канала с правами post/delete; `bot doctor` проверяет.

### 10.4 Игнор своих постов

- `channel_post.via_bot.id == bot.id` → ignore.
- `channel_post.from.id == bot.id` → ignore (если поле есть).
- caption содержит маркер `\u2063` → ignore.
- `channel_post.chat.id` не равен активному каналу → ignore (кроме ЛС владельца для служебных сообщений, если добавим).

## 11. Ручные дропы

Вход:

- `audio` (mp3/flac/m4a/opus/ogg) или `document` с audio MIME/расширением.
- `text` с `open.spotify.com/track/<id>` (и `spotify:track:<id>`).
- Файл + ссылка в caption: ссылка приоритетна для метаданных, файл — для аудио.

Порядок:

1. Проверить канал, игнор своих, `manual_ingest` по `ingest_key = "<channel_id>:<message_id>"`; `update_id` и `file_unique_id` сохраняются для аудита. Это работает и для текстовой ссылки, где `file_unique_id` нет.
2. Если ссылка — резолв Spotify; если файл — скачать (лимит).
3. Проверить дубль по `posts.spotify_id` / `posts.file_unique_id`.
4. Дубль → удалить сырое, ЛС «уже было + ссылка», `manual_ingest.status=duplicate`.
5. Иначе — job priority=100; publish; после успеха удалить сырое, `manual_ingest.status=posted`.
6. Ошибка — сырое оставить, ЛС, `manual_ingest.status=failed`.

Файл + ссылка с расхождением длительности >3 с → не публиковать, ЛС, `missing.csv`. Это защита от «под чужим именем».

Нет Spotify (файл без ссылки, матч не нашёлся) → пост по тегам с пометкой «без Spotify» (manual only), `missing.csv`. Для scheduled такого поста нет: там нужен Spotify-трек.

## 12. Планировщик

APScheduler `AsyncIOScheduler`, `max_instances=1`, `coalesce=True`, `misfire_grace_time=60`.

Тики:

- `publish_tick` — каждую минуту:
  1. Если есть manual pending — один.
  2. Иначе если есть pending `kind='backfill'` и `now - last_backfill >= BACKFILL_INTERVAL_MIN` → один, обновить `last_backfill_at`.
  3. Иначе если есть pending `kind='steady'` и `now - last_steady >= STEADY_INTERVAL_H` → один, обновить `last_steady_at`.
  4. Иначе ничего.

`backfill` — это initial snapshot канала: все активные треки, которые были до первого успешного poll. `steady` — треки, добавленные после `initial_sync_completed`. Пока есть pending backfill, steady не трогаем; после дренажа backfill работает steady. Это и есть переключение из брифа.

- `poll_spotify` — каждые 15 минут.
- `backup_tick` — ежедневно `03:30` Europe/Moscow.
- `cleanup_tick` — ежедневно `04:00`: tmp, старые карточки, jobs `processing` старше 10 минут → pending, missing retry раз в сутки.

Состояние (`last_backfill_at`, `last_steady_at`, `last_poll_at`, `last_backup_at`) — в `runtime_state`, чтобы рестарт не сбрасывал каденцию.

Claim job:

```sql
UPDATE jobs SET status='processing', updated_at=?
WHERE id = (
  SELECT id FROM jobs
  WHERE channel_id=? AND status='pending' AND available_at <= ?
  ORDER BY priority DESC, order_key ASC, created_at ASC LIMIT 1
) AND status='pending';
```

Плюс `asyncio.Lock` в процессе. Если процесс упал в `processing`, cleanup вернёт job в pending; `posts` не даст дубль.

`order_key`: `oldest` — `unixepoch(COALESCE(added_at, now))`; `newest` — отрицательный unixepoch; `playlist` — `position` выбранного источника. Дефолт `BACKFILL_ORDER=oldest` (хронологический архив); меняется конфигом до первого запуска.

Backfill batch size: 1 по умолчанию (`BACKFILL_BATCH_SIZE=1`), чтобы не флудить канал. При 10-минутном тике это 6 треков/час. Если нужно быстрее — конфиг.

Steady: 1 трек каждые 3 часа, если есть pending. Если backlog пуст — тик ничего не делает.

## 13. Дедуп и идемпотентность

- `posts` PK `(channel_id, post_key)`: `spotify:<id>` или `file:<unique_id>`.
- Частичные уникальные индексы по `(channel_id, spotify_id)` и `(channel_id, file_unique_id)`.
- `manual_ingest` PK `ingest_key = "<channel_id>:<message_id>"`; `update_id`/`file_unique_id` — для аудита; повторный update не создаёт job.
- Перед публикацией: `INSERT` в `posts` не делаем; сначала проверка, затем после успеха — запись. Для гонок — `BEGIN IMMEDIATE` + уникальный индекс; второй writer получает `IntegrityError` и не публикует.
- `jobs` уникален по `(channel_id, spotify_id)` среди pending/processing; manual upsert повышает приоритет.
- Дедуп per-channel: тест и прод — разные архивы; тестовый пост не мешает живому посту того же трека.
- Рестарт: `posts` — источник истины; cleanup возвращает зависшие jobs; повторная публикация невозможна.
- Crash после фото, до аудио: `jobs`/`posts` хранят `photo_message_id`; на старте orphan photo удаляется, job возвращается в pending.

## 14. CLI

```
bot run
bot auth
bot poll
bot scan
bot coverage [--fetch] [--fetch-limit N] [--csv] [--json] [--on-disk]
bot backfill --dry-run [--limit N]
bot render --dry-run [<file|url>] [--out STATE/preview]
bot publish --once [--dry-run] [--spotify <id|url>]
bot doctor
bot backup
```

Примеры:

```
docker compose run --rm bot auth
docker compose run --rm bot coverage
docker compose run --rm bot backfill --dry-run --limit 3
docker compose run --rm bot render --dry-run
docker compose run --rm bot doctor
```

`bot render --dry-run` без аргументов — 3 PNG (обычный, длинное название, без обложки/explicit). С аргументом — карточка + 2 варианта. Ничего не отправляет.

`bot coverage`:

```
Spotify tracks: 842 (liked 512, playlists 330)
Covered: 731 (86.8%)  target: 85% — OK
  ISRC: 420
  normalized: 231
  fuzzy: 80
Posted: 120
Missing: 111
Top missing:
  1. ...
```

## 15. Конфиг

`.env.example` (значения — примеры, секреты пустые):

```shell
TG_BOT_TOKEN=
TG_CHANNEL_ID=
TG_TEST_CHANNEL_ID=
TG_OWNER_ID=

SPOTIFY_CLIENT_ID=
SPOTIFY_CLIENT_SECRET=
SPOTIFY_REFRESH_TOKEN=
SPOTIFY_REDIRECT_URI=http://127.0.0.1:8888/callback
PLAYLIST_IDS=

INBOX_DIR=/data/inbox
STATE_DIR=/data/state
FONTS_DIR=/app/FONTS

BACKFILL_INTERVAL_MIN=10
STEADY_INTERVAL_H=3
BACKFILL_BATCH_SIZE=1
BACKFILL_ORDER=oldest
SPOTIFY_POLL_INTERVAL_MIN=15
MAX_UPLOAD_MB=2000
KEEP_AUDIO=true
COVERAGE_TARGET=85

AUDIO_PROVIDER_ORDER=local,streamrip,ytdlp
STREAMRIP_CONFIG=
YTDLP_COOKIES_FILE=
ODESLI_ENABLED=true

USE_LOCAL_BOT_API=true
LOCAL_BOT_API_URL=http://telegram-bot-api:8081
TELEGRAM_API_ID=
TELEGRAM_API_HASH=

PROD_ENABLED=false
TZ=Europe/Moscow
LOG_LEVEL=INFO
```

- `SPOTIFY_REFRESH_TOKEN` — только bootstrap; после `bot auth` источник истины — SQLite.
- `PLAYLIST_IDS` — через запятую; пусто = только liked songs.
- `USE_LOCAL_BOT_API=true` — отдельный сервис `telegram-bot-api`, требует `TELEGRAM_API_ID`/`TELEGRAM_API_HASH`; по умолчанию true, потому что иначе ручной FLAC >20 МБ не скачать. `false` — публичный fallback: 20 МБ на скачивание, 50 МБ на отправку.
- Секреты не коммитить; `.env` в `.gitignore` и `.dockerignore`.

## 16. Docker, деплой, бэкап

- `Dockerfile`: python:3.12-slim, ffmpeg, Deno (для yt-dlp), зависимости из `pyproject.toml`, non-root user, `FONTS/` в образе.
- `docker-compose.yml`:
  - `bot`: build, `env_file: .env`, volumes `./INBOX:/data/inbox`, `./STATE:/data/state`, `./FONTS:/app/FONTS:ro`, `restart: unless-stopped`, healthcheck `curl -f http://127.0.0.1:8080/healthz`.
  - `telegram-bot-api` (по умолчанию): `aiogram/telegram-bot-api:latest`, env `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_LOCAL=1`, volume `./STATE/telegram-bot-api:/var/lib/telegram-bot-api`; image работает uid/gid 101, каталог чоунится `101:101`; bot монтирует тот же volume по тому же пути read-only, чтобы читать локальные файлы.
  - Публичный fallback: `USE_LOCAL_BOT_API=false`, сервис `telegram-bot-api` не запускается (`docker compose up -d bot`); лимиты 20/50 МБ.
- `/healthz`: 200, если scheduler жив, последний `publish_tick` < 5 минут назад, БД доступна; 503 иначе.
- Бэкап: `sqlite3` backup API → `STATE/backup/spotify-YYYYMMDD.sqlite3`, хранить 7; после успешного бэкапа — `runtime_state.last_backup_at`; ошибка — ЛС.
- Логи: stdout, `docker logs`; без секретов.
- Первый запуск:
  1. `.env` заполнить.
  2. Если бот уже работал на публичном API — один раз вызвать `logOut` на облачном API; иначе локальный сервер не получит updates.
  3. `docker compose run --rm bot auth`.
  4. `docker compose run --rm bot coverage` (или `--fetch`).
  5. `docker compose run --rm bot backfill --dry-run --limit 3`.
  6. `docker compose up -d` (bot + telegram-bot-api).
- VPS: 1 vCPU/1 ГБ достаточно для обычного трека; при активном yt-dlp/ffmpeg — swap 1 ГБ; диск ≥20 ГБ, `bot doctor` следит.
- Прод: `PROD_ENABLED=false` → тест; после отмашки `true`, рестарт, `bot publish --once`.

## 17. Тесты и гейты

Автотесты:

- unit: нормализация, матчинг (ISRC/normalized/fuzzy/duration), формат длительности, caption, палитра/размеры, дедуп, claim job.
- integration: SQLite temp, fake Spotify/Telegram (respx/pytest-httpx), провайдеры с mock, транскод короткого сэмпла.
- render: 3 PNG, размеры 1440×1080 (4:3), цвета в ключевых точках, отсутствие исключений; без пиксельного сравнения (хрупко).
- CLI: `coverage`, `backfill --dry-run`, `render --dry-run`, `doctor` на fixture DB.

Гейты:

1. `ruff check .`
2. `mypy .`
3. `pytest -q`
4. `bot render --dry-run` → 3 PNG.
5. `bot coverage` на тестовой библиотеке → процент и CSV.
6. Тест-канал: ручной mp3 → фото + аудио, сырое удалено.
7. Тест-канал: ручной flac → скачан локальным Bot API, транскод, фото + аудио, сырое удалено.
8. Тест-канал: ссылка Spotify → аудио найдено, фото + аудио.
9. Дубль → «уже было», второго поста нет.
10. Рестарт → дублей нет.
11. Scheduled backfill/steady → пост без вмешательства.
12. Прод после отмашки → один живой пост; тестовые посты не блокируют прод (dedup per-channel); старые посты очищены или повторы подтверждены.

Провал гейта: ветку не оставлять, откатить, отчитаться полным текстом ошибки. Коммиты только явными путями; `git add -A` запрещён.

## 18. Что нужно от владельца

- `ref.png` — уже в `docs/ref.png`; визуальный target — `docs/preview/card-mockup.png` (4:3, 8 чипов).
- Spotify app: `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, добавить redirect URI.
- Telegram: токен бота, ID тест-канала и прод-канала, `TG_OWNER_ID`; бот — админ с post/delete.
- `TELEGRAM_API_ID`/`TELEGRAM_API_HASH` — обязательны для локального Bot API (FLAC-дропы); получить на my.telegram.org.
- Прод-канал: старые посты не засеваются, бот начинает новый архив. Перед запуском очистить старые посты или подтвердить, что возможные повторы допустимы. `bot seed` не используем.
- `PLAYLIST_IDS` — какие плейлисты тянуть.
- Tidal/Qobuz/Deezer — есть ли аккаунт; если нет, цепочка работает на yt-dlp, coverage может быть ниже 85%.
- VPS: хост/SSH для деплоя (или деплой отдельной командой владельца).
- Подтвердить визуальные мелочи: белая поверхность + `#F9F9FF` фон; футер `yui.fm` (опционально `@yunakiya`); иконки источника; 3 PNG-фикстуры.
- Подтвердить `BACKFILL_BATCH_SIZE=1`, `BACKFILL_ORDER=oldest` и `COVERAGE_TARGET=85`.

## 19. Порядок реализации (план будет отдельно)

1. Скелет: pyproject, config, logging, SQLite, миграции, CLI, `.env.example`.
2. Spotify: auth PKCE, poll, нормализация, матчинг, coverage, missing.csv.
3. Аудио: local scan, streamrip, yt-dlp, анализ, транскод, `files`.
4. Карточка: палитра, шрифты, иконки, раскладка, 3 dry-run PNG.
5. Telegram: sender, caption, Odesli, manual handler, dedup, safe publish.
6. Планировщик: backfill/steady, очередь, retry, backup, health.
7. Docker, тесты, гейты, тест-канал, прод.
