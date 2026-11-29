# Решения

Решения отсюда не переоткрываются. Если ответа нет — стоп и вопрос владельцу.

## D-001. Источник истины — старый бриф + ручные дропы

Основа: Spotify playlists + `/me/tracks` → OAuth PKCE → backfill/steady → coverage. Ручной `channel_post` — дополнительный вход в ту же очередь, не замена автопостингу.

## D-002. Spotify OAuth 2.0 PKCE

User-token, scopes `user-library-read`, `playlist-read-private`, `playlist-read-collaborative`. Refresh-token в SQLite, `SPOTIFY_REFRESH_TOKEN` только bootstrap. Client Credentials не используется для пользовательских данных.

## D-003. Планировщик, не только события

APScheduler внутри процесса. Backfill каждые 10 минут, steady каждые 3 часа, ручные дропы — вне расписания с приоритетом. Никакого крона на хосте.

## D-004. Цепочка аудио-провайдеров

`local INBOX → streamrip (Tidal/Qobuz/Deezer через подготовленный `STREAMRIP_CONFIG`) → yt-dlp/YouTube → missing.csv`. Env-креды Tidal/Qobuz/Deezer не используются; без конфига streamrip пропускается. Провайдеры взаимозаменяемы; отсутствие платного аккаунта не ломает бота.

## D-005. Локальный Bot API для гибрида

`USE_LOCAL_BOT_API=true` по умолчанию: сервис `aiogram/telegram-bot-api:latest` с `TELEGRAM_LOCAL=1`, до 2 ГБ, нужны `TELEGRAM_API_ID`/`TELEGRAM_API_HASH`; image uid/gid 101, каталог `STATE/telegram-bot-api` чоунится `101:101`, bot монтирует его read-only. Публичный API — fallback: 20 МБ на скачивание, 50 МБ на отправку. `sendAudio` принимает только MP3/M4A, поэтому всё равно транскод в M4A AAC 320.

## D-006. Безопасный порядок публикации

Подготовить → `sendPhoto` → `sendAudio` → удалить сырое. При ошибке удалить частичный пост и оставить сырое. Не удалять сырое первым.

## D-007. Дедуп per-channel по двум ключам

`posts` PK `(channel_id, post_key)`, `post_key` = `spotify:<id>` или `file:<unique_id>`; частичные уникальные индексы по `(channel_id, spotify_id)` и `(channel_id, file_unique_id)`. `manual_ingest` уникален по `(channel_id, message_id)`; дубль того же файла в новом посте ловится по `posts.file_unique_id`. Тестовые посты не расходуют прод; рестарт не плодит дубли.

## D-008. Панель карточки — реальный источник

Liked Songs → «Избранное», плейлист → его имя, ручной дроп → «Из канала». Номер — позиция в источнике; для ручного — сквозной номер поста. Статичное «Избранное · трек №42» запрещено.

## D-009. Кросс-ссылки только реальные

Apple Music / YouTube Music — через Odesli/song.link. Нет ссылки — не выводить. Ссылки не выдумывать; Spotify — из `external_urls.spotify`.

## D-010. Тест-канал по умолчанию

`PROD_ENABLED=false` → активен только `TG_TEST_CHANNEL_ID`. Прод — после явной отмашки, `PROD_ENABLED=true` и рестарта. Бот — админ с post/delete.

## D-011. SQLite WAL + бэкапы

Одна БД в `STATE/`, WAL, `busy_timeout=5000`, `foreign_keys=ON`. Ежедневный бэкап через SQLite backup API, 7 копий в `STATE/backup/`.

## D-012. Карточка 1440×1080 (4:3)

Горизонтальный формат вместо 1080×1350: Telegram меньше режет превью. Pillow, палитра из брифа, белая поверхность на `#F9F9FF`, радиус 48, тонкая обводка, без теней. Визуальный язык `ref.png`: перивинкловые блобы, чипы, нижняя панель, мелкий футер. Шрифты и иконки — в `FONTS/` с лицензиями, рендер без интернета.

## D-013. Coverage — измеряемая метрика

`bot coverage`: процент, разбивка по шагам ISRC/normalized/fuzzy, топ-20 непокрытых, CSV. Цель 85%, но цифра не подгоняется. `missing.csv` — рабочий список, не свалка.

## D-014. Backfill по одному треку

`BACKFILL_BATCH_SIZE=1` по умолчанию: 6 треков/час при 10-минутном тике. Конфигурируемо; дефолт не флудит канал.

## D-015. Секреты только вне git/образа

`.env` или примонтированные secret-файлы; `.gitignore`, `.dockerignore`. Токены/куки не логировать. Ручной дроп удаляется только после успешной публикации.

## D-016. Репозиторий и ветка

`F:\projects\bots\spotify-bot-v3`, ветка `spotify-bot-v3`. Коммиты только явными путями; `git add -A` запрещён. Провал гейта — откат ветки и полный текст ошибки.

## D-017. Очередь: backfill → steady

Первый успешный poll создаёт `kind='backfill'` для всех активных треков канала и выставляет `initial_sync_completed`. Треки, добавленные позже, получают `kind='steady'`. Тик публикует backfill каждые 10 минут, пока он есть; после дренажа — steady каждые 3 часа. `jobs` уникален по `(channel_id, spotify_id)`.

## D-018. Ключ ручного дропа

`manual_ingest.ingest_key = "<channel_id>:<message_id>"` — работает и для файла, и для текстовой ссылки. `update_id`/`file_unique_id` хранятся для аудита. Replay не создаёт job; `posts.file_unique_id` ловит тот же файл в новом посте.

## D-019. Порядок backfill

`BACKFILL_ORDER=oldest` по умолчанию: хронологический архив по `added_at`; `newest` и `playlist` — конфигом. `order_key` в jobs, claim по `priority DESC, order_key ASC`.

## D-020. Удалённые из плейлистов

Если у непубликованного трека все источники `active=0` — pending scheduled job отменяется. Manual jobs не отменяются. Уже опубликованное не удаляется.

## D-021. Coverage историческая

Coverage считается по строкам `files` с `matched_spotify_id`, даже если файл удалён (`deleted_at`). `bot coverage --on-disk` — только текущие файлы. `KEEP_AUDIO=true` по умолчанию.

## D-022. Прод-канал начинается с чистого архива

Старые посты прод-канала не засеваются в `posts`; бот начинает новый архив. Перед запуском старые посты очищаются, иначе возможны повторы уже опубликованных треков. `bot seed` не используем.

## D-023. Восемь чипов: факты трека + факты альбома

Под обложкой: год, длительность, `explicit` (если true), качество (`AAC 320`/`MP3 320` из `files`). Справа под артистом: тип альбома, `трек N`, `N треков`, `диск N`. Текст 26 px, иконка 26 px, паддинги 18/8, gap 10. Нет данных — чип не рисуется, ряд перестраивается. `диск N` можно скрыть конфигом для синглов.

## D-024. Dynamic collections

Playlists and liked songs live in SQLite `collections`; `PLAYLIST_IDS` seeds only once. Any new source backfills its current tracks, then new tracks are steady. Disabled collections are not polled; removing a playlist disables it and never deletes published posts.

## D-025. Owner panel in the same bot

`/start` / `/panel` in the owner DM opens the control panel. It can add playlists by link, toggle liked, sync, show coverage, pause publication, and enable/remove playlists. Prod/test is displayed, not toggled from the panel; `PROD_ENABLED` + restart remains the safety gate.

## D-026. Rich messages and premium emoji

Use Bot API `sendRichMessage` (aiogram `send_rich_message`) for the panel, with `<tg-button>` actions and `<tg-emoji>` from `TgAndroidIcons`. Resolve IDs at runtime via `getStickerSet`; fall back to ordinary emoji and plain text + inline keyboard if rich messages are rejected.

## Открытые (СТОП)

- `СТОП:` Spotify app credentials и redirect URI.
- `СТОП:` Telegram token, channel IDs, owner ID; права админа.
- `СТОП:` `TELEGRAM_API_ID`/`TELEGRAM_API_HASH` для локального Bot API.
- `СТОП:` старые посты прод-канала очистить до запуска (или подтвердить повторы).
- `СТОП:` `PLAYLIST_IDS`.
- `СТОП:` Tidal/Qobuz/Deezer account — если нужен не только YouTube.
- `СТОП:` VPS host/SSH для деплоя.
