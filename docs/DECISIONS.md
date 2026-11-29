# Решения

Решения отсюда не переоткрываются. Если ответа нет — стоп и вопрос владельцу.

## D-001. Источник истины — старый бриф + ручные дропы

Основа: Spotify playlists + `/me/tracks` → OAuth PKCE → backfill/steady → coverage. Ручной `channel_post` — дополнительный вход в ту же очередь, не замена автопостингу.

## D-002. Spotify OAuth 2.0 PKCE

User-token, scopes `user-library-read`, `playlist-read-private`, `playlist-read-collaborative`. Refresh-token в SQLite, `SPOTIFY_REFRESH_TOKEN` только bootstrap. Client Credentials не используется для пользовательских данных.

## D-003. Планировщик, не только события

APScheduler внутри процесса. Backfill каждые 10 минут, steady каждые 3 часа, ручные дропы — вне расписания с приоритетом. Никакого крона на хосте.

## D-004. Цепочка аудио-провайдеров

`local INBOX → streamrip (Tidal/Qobuz, если настроен) → yt-dlp/YouTube → missing.csv`. Провайдеры взаимозаменяемы; отсутствие платного аккаунта не ломает бота.

## D-005. Публичный Bot API по умолчанию

`USE_LOCAL_BOT_API=false`: один сервис, лимит 50 МБ, всё не-MP3/M4A транскодируется в M4A AAC 320. Локальный Bot API — опция через compose profile, требует `TELEGRAM_API_ID`/`TELEGRAM_API_HASH`.

## D-006. Безопасный порядок публикации

Подготовить → `sendPhoto` → `sendAudio` → удалить сырое. При ошибке удалить частичный пост и оставить сырое. Не удалять сырое первым.

## D-007. Дедуп по двум ключам

`posts.post_key` = `spotify:<id>` или `file:<unique_id>`; частичные уникальные индексы по `spotify_id` и `file_unique_id`. `manual_ingest` уникален по `file_unique_id`. Рестарт не плодит дубли.

## D-008. Панель карточки — реальный источник

Liked Songs → «Избранное», плейлист → его имя, ручной дроп → «Из канала». Номер — позиция в источнике; для ручного — сквозной номер поста. Статичное «Избранное · трек №42» запрещено.

## D-009. Кросс-ссылки только реальные

Apple Music / YouTube Music — через Odesli/song.link. Нет ссылки — не выводить. Ссылки не выдумывать; Spotify — из `external_urls.spotify`.

## D-010. Тест-канал по умолчанию

`PROD_ENABLED=false` → активен только `TG_TEST_CHANNEL_ID`. Прод — после явной отмашки, `PROD_ENABLED=true` и рестарта. Бот — админ с post/delete.

## D-011. SQLite WAL + бэкапы

Одна БД в `STATE/`, WAL, `busy_timeout=5000`, `foreign_keys=ON`. Ежедневный бэкап через SQLite backup API, 7 копий в `STATE/backup/`.

## D-012. Карточка 1080×1350

Pillow, палитра из брифа, белая поверхность на `#F9F9FF`, радиус 48, тонкая обводка, без теней. Визуальный язык `ref.png`: перивинкловые блобы, чипы, нижняя панель, мелкий футер. Шрифты и иконки — в `FONTS/` с лицензиями, рендер без интернета.

## D-013. Coverage — измеряемая метрика

`bot coverage`: процент, разбивка по шагам ISRC/normalized/fuzzy, топ-20 непокрытых, CSV. Цель 85%, но цифра не подгоняется. `missing.csv` — рабочий список, не свалка.

## D-014. Backfill по одному треку

`BACKFILL_BATCH_SIZE=1` по умолчанию: 6 треков/час при 10-минутном тике. Конфигурируемо; дефолт не флудит канал.

## D-015. Секреты только вне git/образа

`.env` или примонтированные secret-файлы; `.gitignore`, `.dockerignore`. Токены/куки не логировать. Ручной дроп удаляется только после успешной публикации.

## D-016. Репозиторий и ветка

`F:\projects\bots\spotify-bot-v3`, ветка `spotify-bot-v3`. Коммиты только явными путями; `git add -A` запрещён. Провал гейта — откат ветки и полный текст ошибки.

## Открытые (СТОП)

- `СТОП:` `ref.png` — файл в чате есть, в репозитории `docs/ref.png` пока нет.
- `СТОП:` Spotify app credentials и redirect URI.
- `СТОП:` Telegram token, channel IDs, owner ID; права админа.
- `СТОП:` `PLAYLIST_IDS`.
- `СТОП:` Tidal/Qobuz/Deezer account — если нужен не только YouTube.
- `СТОП:` VPS host/SSH для деплоя.
