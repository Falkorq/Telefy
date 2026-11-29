# RUNBOOK: spotify-bot-v3

Эксплуатация личного канала: Spotify → карточка 1440×1080 + аудио.
Всё работает в Docker Compose: `bot` + локальный `telegram-bot-api`.

## 0. Гейты: автоматические и живые

Это два независимых набора проверок. Автоматические гейты не доказывают,
что бот работает с Telegram/Spotify; живые гейты не заменяют тесты.

### 0.1 Автоматические (без Telegram и Spotify)

Запускать в окружении с dev-зависимостями (`pip install -e ".[dev]"`):
скрипты используют `ruff`, `mypy`, `pytest` и `python` из `PATH` и сами
переходят в корень репозитория.

```powershell
.\scripts\gates.ps1
```

```bash
bash scripts/gates.sh
```

Скрипт выполняет по порядку и останавливается на первой ошибке:

1. `ruff check .`
2. `mypy .`
3. `pytest -q`
4. `python -m spotify_bot render --dry-run --out STATE/preview` — три PNG
   1440×1080 в `STATE/preview`.

`render` создаёт `Settings`, поэтому нужен заполненный `.env` (скопировать
`.env.example`) **или** те же переменные в окружении. `.env` не коммитится.
Если нет ни файла, ни переменных, скрипт печатает имена отсутствующих
настроек и выходит с кодом 1. Проверяются все шесть обязательных настроек
даже при наличии `.env`: пустой `.env.example` не пройдёт.

`.env.example` содержит контейнерные пути (`/data/inbox`, `/data/state`,
`/app/FONTS`), которых нет на хосте. Если рядом с репозиторием есть `FONTS/`,
gate-скрипты на время прогона подставляют локальные каталоги:

```dotenv
INBOX_DIR=./INBOX
STATE_DIR=./STATE
FONTS_DIR=./FONTS
```

Поэтому `render --dry-run` работает на хосте со скопированным
`.env.example` после заполнения токенов. Для ручных команд вне Docker
прописать эти три пути в `.env` явно.

### 0.2 Живые (нужны реальные токены, каналы и Docker)

Разделы 4–5 — ручная приёмка. Нужны реальный `TG_BOT_TOKEN`, ID
тест-канала и прод-канала, `TG_OWNER_ID`, Spotify app с OAuth,
`TELEGRAM_API_ID`/`TELEGRAM_API_HASH` для локального Bot API и Docker
Compose. Автоматические гейты из 0.1 их не заменяют.

Если Docker недоступен, `docker compose config`, `docker build` и
`docker compose up` не считаются выполненными. В этом случае допустима
только статическая проверка YAML; живые гейты остаются непройденными.

## 1. Что должно быть готово

### Сервер

- Ubuntu 24.04 (или другой Linux с Docker), 1 vCPU / 1 ГБ RAM.
- 20 ГБ диска; при активном yt-dlp/ffmpeg — 1 ГБ swap.
- Docker Engine 24+ и Compose v2 (`docker compose version`).
- Открытые порты: только SSH. Наружу ничего публиковать не нужно.

Swap на 1 ГБ (если ещё нет):

```bash
sudo fallocate -l 1G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

### Telegram

1. `@BotFather` → `/newbot` → токен в `TG_BOT_TOKEN`.
2. Бот добавлен в тестовый и прод-канал **администратором** с правами
   «Публикация сообщений» и «Удаление сообщений».
3. Числовые ID каналов (`-100...`) в `TG_TEST_CHANNEL_ID` и `TG_CHANNEL_ID`.
   ID можно получить, переслав пост из канала боту `@userinfobot`, или:

   ```bash
   curl -s "https://api.telegram.org/bot<TOKEN>/getChat?chat_id=@channel_name"
   ```

4. `TG_OWNER_ID` — личный ID владельца (ЛС от бота; владелец должен
   сначала написать боту `/start`).
5. `TELEGRAM_API_ID` и `TELEGRAM_API_HASH` — на <https://my.telegram.org>
   → API development tools. Нужны для локального Bot API; без них
   `telegram-bot-api` не запустится.

### Spotify

1. <https://developer.spotify.com/dashboard> → Create app.
2. Redirect URI: `http://127.0.0.1:8888/callback` — ровно так, как в
   `SPOTIFY_REDIRECT_URI`. Порт наружу не открывается: `bot auth` принимает
   вставленный redirect URL/код вручную.
3. `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` — в `.env`.
4. `PLAYLIST_IDS` — ID плейлистов через запятую
   (`https://open.spotify.com/playlist/<ID>`). Пусто = только «Мне нравится».

### Аудио-провайдеры (опционально)

- По умолчанию: `AUDIO_PROVIDER_ORDER=local,streamrip,ytdlp`. Если провайдер
  не настроен, он просто пропускается, цепочка идёт дальше.
- **Tidal/Qobuz/Deezer** (streamrip): бот читает только готовый конфиг
  `STREAMRIP_CONFIG`. Переменные `TIDAL_*`/`QOBUZ_*`/`DEEZER_*` **не
  поддерживаются**. Подготовить `streamrip.toml` для streamrip 2.1.0
  (проще всего на машине, где streamrip уже настроен: `rip` запросит login
  при первом Tidal/Qobuz URL; Deezer ARL и Qobuz-креды лежат в секциях
  `[deezer]`/`[qobuz]` конфига). Положить файл в `STATE/streamrip.toml`,
  выставить `chmod 600`, указать
  `STREAMRIP_CONFIG=/data/state/streamrip.toml`. Без конфига streamrip
  пропускается, цепочка идёт в yt-dlp. Пример запуска login внутри образа:

  ```bash
  docker compose run --rm --no-deps -it --entrypoint rip bot \
    --config-path /data/state/streamrip.toml \
    -f /data/state/tmp url <tidal-or-qobuz-url>
  ```
- **yt-dlp cookies** (нужны на datacenter IP): положить `cookies.txt` в
  `STATE/` и указать `YTDLP_COOKIES_FILE=/data/state/cookies.txt`.
- `ODESLI_ENABLED=false` отключает и кросс-ссылки в caption, и поиск
  Tidal/Qobuz URL для streamrip.

## 2. Установка

```bash
git clone <repo> spotify-bot-v3
cd spotify-bot-v3

cp .env.example .env
chmod 600 .env
# заполнить .env: токен, каналы, owner, Spotify, api_id/hash

mkdir -p INBOX STATE STATE/telegram-bot-api
sudo chown -R 1000:1000 INBOX STATE   # uid контейнерного пользователя app
sudo chown -R 101:101 STATE/telegram-bot-api  # uid/gid локального Bot API
```

Проверить, что `FONTS/` на месте. Каталог монтируется в контейнер
read-only и **перекрывает** встроенные шрифты: пустой `FONTS/` сломает
рендер карточек.

Собрать образ:

```bash
docker compose build
```

## 3. Первый запуск

### 3.1 Один раз выйти из облачного Bot API

Если этот бот когда-либо работал через `api.telegram.org`, перед первым
запуском локального сервера нужно вызвать `logOut`. Иначе локальный сервер
может не получать updates:

```bash
set -a; . ./.env; set +a
curl -fsS "https://api.telegram.org/bot${TG_BOT_TOKEN}/logOut"
```

После `logOut` облачный Bot API не принимает бота 10 минут. Локальный — можно
запускать сразу.

### 3.2 Spotify auth

```bash
docker compose run --rm --no-deps bot auth
```

Команда печатает URL согласия, принимает вставленный redirect URL или `code`
и сохраняет refresh-token в `STATE/spotify.db`. Повторно проходить auth нужно
только при отзыве доступа/смене аккаунта.

`SPOTIFY_REFRESH_TOKEN` в `.env` — только bootstrap, если в БД токенов ещё нет.
После `auth` источник истины — SQLite.

### 3.3 Coverage и пробный backfill

```bash
docker compose run --rm --no-deps bot coverage
docker compose run --rm --no-deps bot coverage --csv   # STATE/reports/missing.csv
docker compose run --rm --no-deps bot backfill --dry-run --limit 3
```

Coverage — измеренная цифра, не цель. Если она ниже `COVERAGE_TARGET=85`,
смотреть `STATE/reports/missing.csv` и провайдеры (Tidal/Qobuz, yt-dlp).

`backfill --dry-run` рисует карточки в `STATE/preview` и ничего не отправляет.
Проверить 3 PNG глазами до первого поста.

### 3.4 Запуск

```bash
docker compose up -d
docker compose ps
docker compose logs -f bot
```

По умолчанию `PROD_ENABLED=false`: активен только `TG_TEST_CHANNEL_ID`.
Прод-канал игнорируется до явной отмашки.

Проверка здоровья:

```bash
docker compose exec bot curl -fsS http://127.0.0.1:8080/healthz
docker inspect --format '{{.State.Health.Status}}' "$(docker compose ps -q bot)"
```

`/healthz` отдаёт 200, если планировщик тикал последние 5 минут, последний
тик без ошибки и БД доступна. Иначе 503.

Логи локального Bot API:

```bash
docker compose logs -f telegram-bot-api
```

Локальный Bot API — образ `aiogram/telegram-bot-api`; он работает от uid/gid
101 и пишет в `STATE/telegram-bot-api` (владелец 101:101, см. раздел 2).
Healthcheck у сервиса нет: `depends_on` ждёт только `service_started`, а бот
повторяет запросы, пока сервер поднимается.

## 4. Тест-канал: ручная приёмка (живые гейты 6–11)

Предусловия: `PROD_ENABLED=false`, бот — админ тестового канала с правами
post/delete, локальный Bot API жив (нужен для FLAC). Нужны реальные
токены/каналы и Docker; без реального прогона пункты не считаются
пройденными.

Подготовка:

- [ ] `docker compose run --rm --no-deps bot doctor` — токен, доступ к
  каналу, права, диск, ffmpeg, шрифты. Предупреждения разобрать.
- [ ] `docker compose run --rm --no-deps bot coverage` — измеренный процент;
  при необходимости `--csv`. Цель `COVERAGE_TARGET=85` не округлять вверх.
- [ ] `docker compose run --rm --no-deps bot backfill --dry-run --limit 3` —
  три карточки в `STATE/preview`, ничего не отправлено. Посмотреть PNG глазами.

Ручные дропы:

- [ ] **MP3 (гейт 6).** Кинуть mp3 в тестовый канал. Ожидаемо: фото + аудио,
  сырой пост удалён, в ЛС «✅ Готово» со ссылкой.
- [ ] **FLAC (гейт 7).** Кинуть flac. Локальный Bot API скачивает без лимита,
  бот транскодирует в M4A AAC 320, публикует фото + аудио, сырой пост удалён.
  Если включён публичный API, FLAC >20 МБ — ожидаемая ошибка с ЛС и сырым
  постом на месте.
- [ ] **Spotify-ссылка (гейт 8).** Текст `https://open.spotify.com/track/<id>`.
  Бот находит аудио, публикует фото + аудио; метаданные и обложка из Spotify.
- [ ] **Файл + ссылка в caption.** Ссылка приоритетна для метаданных; при
  расхождении длительности >3 с пост не выходит, приходит ЛС, сырой пост
  остаётся.
- [ ] **Дубль (гейт 9).** Повторить тот же файл/ссылку. Ожидаемо: «Уже было»,
  второго поста нет, сырой пост удалён, в `posts` одна запись.
- [ ] **Рестарт (гейт 10).** `docker compose restart bot`; дублей нет, очередь
  продолжается, `/healthz` отдаёт 200. Повторить дроп после рестарта — «Уже
  было».
- [ ] **Scheduled backfill/steady (гейт 11).** Дождаться одного поста без
  ручного вмешательства: backfill идёт каждые 10 минут по одному треку,
  steady — один трек каждые 3 часа после дренажа backfill. Проверить карточку,
  источник в панели и `posts`.

Документ с non-audio MIME/расширением (PDF и т.п.) игнорируется, даже если
в caption есть Spotify-ссылка; ссылку отправляйте отдельным текстовым постом.

Если все пункты раздела 4 отмечены — переходить к проду. Автоматические
гейты (раздел 0.1) должны быть зелёными отдельно.

## 5. Прод (живой гейт 12)

Прод включается только после того, как раздел 4 пройден **и владелец дал
отдельную отмашку**. До этого момента в `.env` стоит `PROD_ENABLED=false`.

### 5.1 Очистить старые посты

Бот **не засевает** старые посты прод-канала: он начинает новый архив.
Если в прод-канале уже есть посты, удалить их вручную (Telegram позволяет
выбрать и удалить пачку) или осознанно подтвердить, что возможны повторы.
`bot seed` не существует.

- [ ] Сделать свежий бэкап (`bot backup`) перед переключением.
- [ ] `docker compose stop bot` на время уборки прод-канала.
- [ ] Удалить старые посты бота/канала или письменно подтвердить риск повторов.
- [ ] Убедиться, что бот остаётся админом прод-канала.

### 5.2 Включить прод

```bash
# .env
PROD_ENABLED=true

docker compose up -d --force-recreate bot
docker compose logs -f bot
```

- [ ] В логе старта: `active channel -100...` — это должен быть прод-канал.
- [ ] Один живой пост для проверки:

  ```bash
  docker compose run --rm --no-deps bot publish --once
  # или конкретный трек:
  docker compose run --rm --no-deps bot publish --once --spotify <id|url>
  ```

- [ ] Проверить фото + аудио, caption, ссылки, теги, отсутствие дубля.
- [ ] После успешного `publish --once` выставляются `last_backfill_at` и
  `last_steady_at`, поэтому планировщик не публикует второй пост сразу;
  останавливать контейнер не нужно.
- [ ] Проверить дедуп per-channel: тот же трек, уже опубликованный в
  тест-канале, должен опубликоваться в проде (у прод-канала своя история
  `posts`/`jobs`).
- [ ] Дальше работает планировщик: backfill каждые 10 минут (1 трек), steady —
  1 трек каждые 3 часа после дренажа backfill.

### 5.3 Откат на тест

```bash
# .env
PROD_ENABLED=false

docker compose up -d --force-recreate bot
```

- [ ] В логе старта активен тест-канал, новых постов в проде нет.
- [ ] При необходимости удалить посты бота из прод-канала вручную.
- [ ] База и очередь не сбрасываются: после повторного включения прода бот
  продолжит с того же места. Это не сброс состояния — для восстановления БД
  использовать раздел 6.

## 6. Бэкап и восстановление

Автоматически: каждый день в 03:30 Europe/Moscow через SQLite backup API,
`STATE/backup/spotify-YYYYMMDD.sqlite3`, хранится 7 копий.

Вручную:

```bash
docker compose run --rm --no-deps bot backup
ls -lh STATE/backup/
```

Скопировать бэкапы с сервера (rsync/scp) — обязательно, диск VPS не бэкап.

Восстановление:

```bash
docker compose stop bot
cp STATE/backup/spotify-YYYYMMDD.sqlite3 STATE/spotify.db
rm -f STATE/spotify.db-wal STATE/spotify.db-shm
docker compose up -d bot
docker compose logs -f bot
```

`STATE/spotify.db` должен быть доступен uid 1000:

```bash
sudo chown 1000:1000 STATE/spotify.db
```

## 7. Обновление

```bash
git pull
docker compose build
docker compose up -d bot
docker compose logs -f bot
```

Перед обновлением — бэкап (`bot backup`). Миграции только аддитивные и
применяются автоматически при старте.

## 8. Публичный Bot API (fallback)

Локальный сервер — основной режим: ручные FLAC любого размера, отправка до
2 ГБ. Публичный API нужен, если нет `api_id`/`api_hash` или локальный сервер
недоступен.

```bash
# .env
USE_LOCAL_BOT_API=false

docker compose -f docker-compose.yml -f compose.public-api.yml \
  up -d --no-deps bot
```

`--no-deps` обязателен: иначе Compose поднимет `telegram-bot-api` из
`depends_on`.

Ограничения публичного API:

- скачивание ручного файла — до 20 МБ;
- отправка — до 50 МБ;
- FLAC больше 20 МБ не скачается: бот оставит сырой пост и пришлёт ЛС.

Вернуться на локальный API:

```bash
# .env
USE_LOCAL_BOT_API=true

docker compose up -d --force-recreate bot
```

При возврате с локального API на публичный сначала выйти из локального
сервера, чтобы облачный API снова принимал бота:

```bash
docker compose exec bot sh -c \
  'curl -fsS "http://telegram-bot-api:8081/bot${TG_BOT_TOKEN}/logOut"'
docker compose stop telegram-bot-api

# .env: USE_LOCAL_BOT_API=false
docker compose -f docker-compose.yml -f compose.public-api.yml \
  up -d --no-deps bot
```

10-минутный lockout после `logOut` относится только к переходу
облако → локальный API (раздел 3.1); при возврате на публичный API он не
нужен.

## 9. Диагностика

### Бот не получает посты из канала

- `TG_TEST_CHANNEL_ID`/`TG_CHANNEL_ID` и `PROD_ENABLED` — проверить активный
  канал в логе старта.
- Бот — админ канала с правами post/delete. При старте бот делает `getMe` и
  `getChatMember`; при проблеме приходит ЛС.
- `Conflict: terminated by other getUpdates request` — запущен второй
  polling-процесс (старый контейнер, `bot run` на хосте). Остановить лишний.

### `/healthz` отдаёт 503

```bash
docker compose logs --tail=200 bot
docker compose exec bot curl -v http://127.0.0.1:8080/healthz
```

Причины: планировщик не стартовал, последний тик старше 5 минут (долгий
yt-dlp/ffmpeg), ошибка тика, БД недоступна.

### Локальный Bot API не стартует

```bash
docker compose logs telegram-bot-api
docker compose config | grep -A3 telegram-bot-api
```

- Пустые `TELEGRAM_API_ID`/`TELEGRAM_API_HASH`.
- Занят порт 8081 внутри сети (маловероятно).
- Нет прав на `STATE/telegram-bot-api` (нужен владелец 101:101; образ
  работает от uid/gid 101).

### `file is too big` / ручной FLAC не скачивается

- Проверить `USE_LOCAL_BOT_API=true` и что `telegram-bot-api` жив.
- Проверить общий volume: `./STATE/telegram-bot-api` смонтирован и в `bot`
  (`/var/lib/telegram-bot-api:ro`), и в `telegram-bot-api`.
- Публичный API: лимит 20 МБ на скачивание — это ожидаемо.

### Spotify auth

- `Spotify is not authorized` → `docker compose run --rm --no-deps bot auth`.
- `invalid_grant` → refresh-token отозван, повторить auth.
- Coverage не растёт → смотреть `STATE/reports/missing.csv`, проверить
  yt-dlp/Deno/ffmpeg и cookies.

### Карточки не рендерятся

- `FONTS/` пуст или перекрыт пустым bind-mount.
- Проверить `docker compose exec bot ls /app/FONTS`.
- `bot render --dry-run` пишет 3 PNG в `STATE/preview`; ошибка рендера
  приходит в ЛС, в канал ничего не публикуется.

### Диск

```bash
df -h
docker system df
```

`bot doctor` предупреждает при <2 ГБ. Чистить: `STATE/tmp`, старые карточки
(cleanup-тик делает это сам), `docker image prune`.

## 10. Полезные команды

```bash
docker compose ps
docker compose logs -f bot
docker compose restart bot
docker compose exec bot sh
docker compose run --rm --no-deps bot doctor
docker compose run --rm --no-deps bot coverage --json
docker compose run --rm --no-deps bot publish --once --dry-run
```

Секреты не печатать в чат и не коммитить. `.env` — только на сервере,
права `600`.
