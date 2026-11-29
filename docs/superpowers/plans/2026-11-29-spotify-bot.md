# Spotify → Telegram Bot v3 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Личный Telegram-канал, который сам наполняется треками из Spotify (плейлисты + liked songs), плюс ручные дропы файла/ссылки, с карточкой 1440×1080, аудио, дедупом и coverage.

**Architecture:** Один Python-процесс: aiogram long polling + APScheduler + SQLite. Spotify poll создаёт persistent jobs; publish tick проводит job через audio acquisition, matching, transcode, card render и Telegram sender. Ручной `channel_post` идёт в ту же очередь с приоритетом. Дедуп per-channel.

**Tech Stack:** Python 3.12, aiogram 3, httpx, Pillow, mutagen, rapidfuzz, APScheduler, aiosqlite, pydantic-settings, typer, ffmpeg, yt-dlp, streamrip (optional), Docker Compose.

**Spec:** `docs/superpowers/specs/2026-11-29-spotify-bot-design.md`

## Global Constraints

- Python 3.12; `ruff check .`, `mypy .`, `pytest -q` должны быть зелёными после каждой задачи.
- SQLite WAL, `busy_timeout=5000`, `foreign_keys=ON`; миграции только аддитивные.
- Spotify OAuth 2.0 PKCE, scopes `user-library-read`, `playlist-read-private`, `playlist-read-collaborative`; refresh-token в SQLite.
- Карточка 1440×1080 (4:3), 8 чипов; палитра и layout из spec; рендер без интернета.
- `sendAudio` только MP3/M4A; всё остальное транскодируется в M4A AAC 320.
- Локальный Bot API по умолчанию (`USE_LOCAL_BOT_API=true`), `MAX_UPLOAD_MB=2000`; публичный fallback — 20 МБ download / 50 МБ upload.
- Backfill: 10 минут, batch 1, `BACKFILL_ORDER=oldest`; steady: 3 часа; manual priority 100.
- Дедуп per-channel: `posts` PK `(channel_id, post_key)`; тестовые посты не расходуют прод.
- Публикация: подготовить → `sendPhoto` → `sendAudio` → удалить сырое; при ошибке удалить частичный пост и оставить сырое.
- `PROD_ENABLED=false` по умолчанию; прод только после явной отмашки.
- Секреты только `.env`/secret-файлы; не в git, не в образ, не в логи.
- Коммиты только явными путями; `git add -A` запрещён. Провал гейта — откат ветки и полный текст ошибки.
- Источник истины — `docs/DECISIONS.md` и spec; не переоткрывать решения.

## Review Focus

1. **Текстовая ссылка без `file_unique_id`** — должна дедуплицироваться по `ingest_key = channel_id:message_id`, а не падать на `file_unique_id`; тест в Task 8.
2. **FLAC >20 МБ при публичном API** — должен быть отклонён с ЛС, сырое остаётся; при local API — скачан и транскодирован; тест в Task 8/10.
3. **Crash после фото, до аудио** — orphan photo удаляется на старте, job возвращается в pending; тест в Task 9.
4. **Трек удалён из всех плейлистов до публикации** — pending scheduled job отменяется; manual не отменяется; тест в Task 3.
5. **Тестовый пост, затем прод** — per-channel dedup не должен блокировать тот же трек в проде; тест в Task 9/12.

---

## File Structure

```
pyproject.toml
.env.example
Dockerfile
docker-compose.yml
compose.public-api.yml
src/spotify_bot/
  __init__.py
  __main__.py
  config.py
  logging.py
  models.py
  db.py
  cli.py
  spotify/
    __init__.py
    auth.py
    client.py
    normalize.py
    matcher.py
    poll.py
  audio/
    __init__.py
    analyze.py
    transcode.py
    service.py
    providers/
      __init__.py
      base.py
      local.py
      ytdlp.py
      streamrip.py
  card/
    __init__.py
    palette.py
    fonts.py
    icons.py
    cover.py
    layout.py
    render.py
  telegram/
    __init__.py
    links.py
    sender.py
    download.py
    manual.py
    bot.py
    health.py
  queue.py
  publish.py
  scheduler.py
  coverage.py
  backup.py
tests/
  conftest.py
  test_config.py
  test_db.py
  test_cli.py
  test_spotify_auth.py
  test_spotify_client.py
  test_poll.py
  test_queue.py
  test_normalize.py
  test_analyze.py
  test_matcher.py
  test_coverage.py
  test_providers.py
  test_transcode.py
  test_audio_service.py
  test_card_text.py
  test_card_render.py
  test_links.py
  test_sender.py
  test_manual.py
  test_publish.py
  test_scheduler.py
  test_backup.py
  test_wiring.py
  integration/
    test_pipeline.py
  fixtures/
    cover.png
    sample.mp3
scripts/
  vendor_material_symbols.py
  gates.ps1
  gates.sh
docs/
  RUNBOOK.md
  preview/card-mockup.png   # уже есть, visual target
  ref.png                   # уже есть
```

Each file has one responsibility. Grouped by domain, not layer.

---

### Task 1: Skeleton, Config, Models, DB, CLI

**Files:**
- Create: `pyproject.toml`, `.env.example`, `src/spotify_bot/__init__.py`, `src/spotify_bot/__main__.py`, `src/spotify_bot/config.py`, `src/spotify_bot/logging.py`, `src/spotify_bot/models.py`, `src/spotify_bot/db.py`, `src/spotify_bot/cli.py`
- Test: `tests/conftest.py`, `tests/test_config.py`, `tests/test_db.py`, `tests/test_cli.py`

**Interfaces:**
- Produces `Settings` (pydantic-settings) with fields from `.env.example`; `get_settings() -> Settings`; `Settings.active_channel_id: int`; `Settings.playlist_id_list: list[str]`; `Settings.provider_order: list[str]`; `Settings.db_path: Path`; `Settings.is_local_bot_api: bool`; `Settings.download_limit_mb: int`; `Settings.upload_limit_mb: int`.
- Produces dataclasses `Track`, `TrackSource`, `AudioFile`, `Job`, `Post`, `ManualIngest` in `models.py`.
- Produces `Database(path: Path)` with `async connect()`, `async migrate()`, `async close()`, `async execute(sql, params=())`, `async fetch_all(sql, params=()) -> list[dict]`, `async fetch_one(sql, params=()) -> dict | None`, `async scalar(sql, params=()) -> object`, `async set_state(key, value)`, `async get_state(key, default=None)`, `async upsert_track(track)`, `async upsert_source(source)`, `async get_active_tracks(channel_id)`, `async get_primary_source(spotify_id) -> TrackSource | None`, `async get_files()`, `async upsert_file(file)`, `async record_manual_ingest(ingest) -> bool`, `async get_post(channel_id, spotify_id=None, file_unique_id=None) -> Post | None`, `async insert_post(post)`, `async count_posts(channel_id) -> int`.
- Produces `app = typer.Typer()` and `main()`; `python -m spotify_bot --help` exits 0.

- [ ] **Step 1: Write failing config tests** in `tests/test_config.py`

```python
def test_test_channel_is_default():
    s = Settings(
        tg_bot_token="x", tg_channel_id=100, tg_test_channel_id=200,
        tg_owner_id=1, spotify_client_id="cid", spotify_client_secret="sec",
        _env_file=None,
    )
    assert s.active_channel_id == 200
    assert s.prod_enabled is False
    assert s.is_local_bot_api is True
    assert s.download_limit_mb == 2000

def test_public_api_limits():
    s = Settings(..., use_local_bot_api=False, _env_file=None)
    assert s.download_limit_mb == 20
    assert s.upload_limit_mb == 50
```

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_config.py -q`  
Expected: FAIL with `ImportError`/`ValidationError` because `Settings` is missing.

- [ ] **Step 3: Implement `config.py`, `logging.py`, `models.py`**

`config.py` uses `SettingsConfigDict(env_file=".env", extra="ignore")`. All required fields are required; `tg_bot_token`, `spotify_client_secret`, `spotify_refresh_token`, `telegram_api_hash` use `SecretStr`. Defaults: `prod_enabled=False`, `use_local_bot_api=True`, `max_upload_mb=2000`, `backfill_interval_min=10`, `steady_interval_h=3`, `backfill_batch_size=1`, `backfill_order="oldest"`, `spotify_poll_interval_min=15`, `coverage_target=85`, `keep_audio=True`, `audio_provider_order="local,streamrip,ytdlp"`, `ytdlp_cookies_file=None`, `streamrip_config=None`, `odesli_enabled=True`, `tz="Europe/Moscow"`, `log_level="INFO"`. `active_channel_id` returns `tg_channel_id if prod_enabled else tg_test_channel_id`. `download_limit_mb`/`upload_limit_mb` clamp to 20/50 when `not use_local_bot_api`. `db_path = state_dir / "spotify.db"`.

`models.py` uses frozen dataclasses with the fields in spec §6. `TrackSource.collection_type: Literal["liked", "playlist", "manual"]`; `Job.kind: Literal["backfill", "steady", "manual"]`; `Job.status: Literal["pending", "processing", "missing", "failed", "cancelled", "done"]`.

`tests/conftest.py` provides reusable fixtures: `settings` (test channel 200, prod 100, temp dirs), `db` (temp SQLite, migrated, closed), `track`, `audio_file`, `card_data`, `fake_sender`, `fake_bot`, `clock`. Later tests may add local fixtures, but these names are stable.

- [ ] **Step 4: Write failing DB migration test** in `tests/test_db.py`

```python
@pytest.mark.asyncio
async def test_migrate_creates_tables(tmp_path):
    db = Database(tmp_path / "test.db")
    await db.connect()
    await db.migrate()
    names = await db.fetch_all("select name from sqlite_master where type='table'")
    assert {"tracks", "track_sources", "files", "jobs", "posts",
            "manual_ingest", "auth", "runtime_state", "schema_version"} <= {r["name"] for r in names}
    assert await db.get_state("missing", "fallback") == "fallback"
    await db.close()
```

- [ ] **Step 5: Run and verify failure**

Run: `pytest tests/test_db.py -q`  
Expected: FAIL because `Database` is missing.

- [ ] **Step 6: Implement `db.py` with the full schema from spec §6**

Use `aiosqlite.connect(path)`; `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON`. `MIGRATIONS` is a tuple with one SQL string creating all tables/indexes from spec §6, including `jobs.raw_chat_id`, `jobs.raw_message_id`, `tracks.album_type`, `tracks.total_tracks`, `files.deleted_at`. `migrate()` reads `schema_version`, applies missing migrations in a transaction, inserts the version. Add `fetch_all(sql, params=())` and `fetch_one` helpers for tests and later tasks.

- [ ] **Step 7: Write failing CLI test** in `tests/test_cli.py`

```python
def test_help():
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "run" in result.output
```

- [ ] **Step 8: Implement `cli.py` and `__main__.py`**

`app = typer.Typer(no_args_is_help=True)`; register `run`, `auth`, `poll`, `scan`, `coverage`, `backfill`, `render`, `publish`, `doctor`, `backup` as stubs that later tasks fill. `__main__.py` calls `app()`. `main()` is the console script entry `bot = "spotify_bot.cli:main"`.

- [ ] **Step 9: Add `pyproject.toml` and `.env.example`**

Dependencies: `aiogram>=3.13`, `httpx>=0.27`, `Pillow>=11`, `mutagen>=1.47`, `rapidfuzz>=3.9`, `APScheduler>=3.10,<4`, `aiosqlite>=0.20`, `pydantic-settings>=2.5`, `typer>=0.12`, `python-dotenv>=1.0`, `unidecode>=1.3`. Optional `audio` extra: `yt-dlp`, `streamrip`. Dev: `pytest`, `pytest-asyncio`, `respx`, `ruff`, `mypy`. Configure `[tool.pytest.ini_options] asyncio_mode = "auto"`, `[tool.ruff] line-length = 100`, `[tool.mypy] python_version = "3.12"`, strict-ish (`disallow_untyped_defs = true`).

- [ ] **Step 10: Run tests and commit**

Run: `pytest tests/test_config.py tests/test_db.py tests/test_cli.py -q`  
Expected: PASS.

```bash
git add pyproject.toml .env.example src/spotify_bot/__init__.py src/spotify_bot/__main__.py src/spotify_bot/config.py src/spotify_bot/logging.py src/spotify_bot/models.py src/spotify_bot/db.py src/spotify_bot/cli.py tests/conftest.py tests/test_config.py tests/test_db.py tests/test_cli.py
git commit -m "feat: project skeleton, config, models, database"
```

---

### Task 2: Spotify OAuth PKCE + Client

**Files:**
- Create: `src/spotify_bot/spotify/__init__.py`, `src/spotify_bot/spotify/auth.py`, `src/spotify_bot/spotify/client.py`
- Modify: `src/spotify_bot/db.py` — add `get_auth(key)` / `set_auth(key, value)` helpers for the `auth` table.
- Test: `tests/test_spotify_auth.py`, `tests/test_spotify_client.py`

**Interfaces:**
- Produces `PkcePair(verifier, challenge)`; `create_pkce() -> PkcePair`; `build_auth_url(settings, state, pkce) -> str`; `async exchange_code(settings, code, verifier, http) -> SpotifyTokens`; `SpotifyTokens(access_token, refresh_token, expires_at)`.
- Produces `SpotifyAuth(db, settings, http)` with `async ensure_token(force: bool = False) -> str`; stores JSON under `auth` key `spotify_tokens` via `db.set_auth`, reads via `db.get_auth`; refreshes when `<60s` left or `force=True`.
- Produces `TokenProvider` protocol: `async def __call__(force: bool = False) -> str`; `SpotifyAuth.ensure_token` satisfies it.
- Produces `SpotifyClient(http, token_provider: TokenProvider)` with `async get_track(track_id) -> Track`; `async search_track(isrc: str | None, title: str, artist: str, duration_ms: int | None = None) -> Track | None`; `iter_liked() -> AsyncIterator[TrackSourceItem]`; `iter_playlist_tracks(playlist_id) -> AsyncIterator[TrackSourceItem]`; `async get_playlist(playlist_id) -> PlaylistInfo`.
- `TrackSourceItem(track: Track, source: TrackSource)`; `PlaylistInfo(id: str, name: str)`.

- [ ] **Step 1: Write failing auth tests**

```python
def test_auth_url_has_pkce_and_scopes():
    p = create_pkce()
    url = build_auth_url(settings, "state123", p)
    assert "code_challenge_method=S256" in url
    assert "user-library-read" in url
    assert "playlist-read-private" in url
    assert p.verifier in url or "code_challenge=" in url

@pytest.mark.asyncio
async def test_refresh_persists_new_token(db, respx_mock):
    respx_mock.post("https://accounts.spotify.com/api/token").mock(
        return_value=httpx.Response(200, json={
            "access_token": "new", "refresh_token": "r2", "expires_in": 3600,
        })
    )
    auth = SpotifyAuth(db, settings, httpx.AsyncClient())
    token = await auth.ensure_token()
    assert token == "new"
    assert "r2" in await db.get_auth("spotify_tokens")
```

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_spotify_auth.py -q`  
Expected: FAIL because `auth.py` is missing.

- [ ] **Step 3: Implement `auth.py`**

Add `Database.get_auth(key) -> str | None` and `Database.set_auth(key, value)` to `db.py` (upsert into `auth`, update `updated_at`). PKCE: `secrets.token_urlsafe(64)`, SHA-256, base64url without `=`. Auth URL: `https://accounts.spotify.com/authorize` with `client_id`, `response_type=code`, `redirect_uri`, `code_challenge_method=S256`, `code_challenge`, `state`, `scope` (space-joined). Token exchange: `POST https://accounts.spotify.com/api/token` form fields `grant_type=authorization_code`, `code`, `redirect_uri`, `client_id`, `code_verifier`; include `client_secret` if configured. Refresh: `grant_type=refresh_token`, `refresh_token`, `client_id`, optional secret. Persist `SpotifyTokens` JSON with `expires_at = time.time() + expires_in` via `db.set_auth("spotify_tokens", json.dumps(...))`. If DB empty, use `spotify_refresh_token` as bootstrap; call refresh. `ensure_token` returns valid access token.

- [ ] **Step 4: Write failing client tests**

```python
@pytest.mark.asyncio
async def test_get_track_maps_metadata(respx_mock):
    respx_mock.get("https://api.spotify.com/v1/tracks/abc").mock(
        return_value=httpx.Response(200, json=track_json)
    )
    async def token(force: bool = False): return "token"
    client = SpotifyClient(httpx.AsyncClient(), token)
    track = await client.get_track("abc")
    assert track.title == "The Less I Know the Better"
    assert track.album_type == "album"
    assert track.total_tracks == 13

@pytest.mark.asyncio
async def test_search_track_by_isrc(respx_mock):
    respx_mock.get("https://api.spotify.com/v1/search").mock(
        return_value=httpx.Response(200, json={"tracks": {"items": [track_json]}})
    )
    async def token(force: bool = False): return "token"
    client = SpotifyClient(httpx.AsyncClient(), token)
    track = await client.search_track("USQE91500001", "The Less I Know the Better", "Tame Impala", 216000)
    assert track.isrc == "USQE91500001"

@pytest.mark.asyncio
async def test_liked_pagination(respx_mock):
    ... two pages with next ...
    items = [x async for x in client.iter_liked()]
    assert [i.track.spotify_id for i in items] == ["a", "b"]
```

- [ ] **Step 5: Implement `client.py`**

`_request(method, url, **kwargs)` handles 429 with `Retry-After` (max 5), 5xx exponential backoff, 401 by refreshing via token provider. `get_track` maps JSON to `Track` (artists join `, `, year from `release_date[:4]`, ISRC, cover `images[0].url`, `album.album_type`, `album.total_tracks`, `track_number`, `disc_number`, `external_urls.spotify`, `explicit`). `search_track` calls `/search?type=track&limit=5&q=isrc:<isrc>` when isrc is non-empty; if no exact ISRC match, calls `q=track:<title> artist:<artist>`; picks exact normalized title+artist first, else the highest `rapidfuzz.fuzz.token_set_ratio` with `abs(duration_ms/1000 - candidate.duration_ms/1000) <= 3`; returns `None` if nothing scores. Use a local `_norm` in `client.py` (lowercase + strip punctuation/whitespace) so Task 2 stays independent of Task 4. `iter_liked` calls `/me/tracks?limit=50&offset=...`, source `collection_type="liked"`, `collection_id="liked"`, `collection_name="Избранное"`, `position=offset+i+1`, `added_at` from item. `iter_playlist_tracks` calls `/playlists/{id}/tracks?limit=100&offset=...`, source `collection_type="playlist"`, `collection_id=id`, `collection_name` from `get_playlist`, `position=offset+i+1`, `added_at` from item. `get_playlist` maps `name`.

- [ ] **Step 6: Run tests and commit**

Run: `pytest tests/test_spotify_auth.py tests/test_spotify_client.py -q`  
Expected: PASS.

```bash
git add src/spotify_bot/spotify/__init__.py src/spotify_bot/spotify/auth.py src/spotify_bot/spotify/client.py tests/test_spotify_auth.py tests/test_spotify_client.py
git commit -m "feat: Spotify PKCE auth and API client"
```

---

### Task 3: Poll, Jobs, Backfill/Steady State Machine

**Files:**
- Create: `src/spotify_bot/spotify/poll.py`, `src/spotify_bot/queue.py`
- Test: `tests/test_poll.py`, `tests/test_queue.py`

**Interfaces:**
- `SpotifyPoller(db, client, settings)` with `async poll(channel_id) -> PollResult`; `PollResult(added: int, updated: int, enqueued: int, cancelled: int)`.
- `JobQueue(db)` with `async enqueue_scheduled(channel_id, track, kind, order_key) -> None`; `async enqueue_manual(channel_id, spotify_id, file_path, file_unique_id, raw_chat_id, raw_message_id) -> int`; `async claim(channel_id, kind: str | None = None) -> Job | None`; `async complete(job_id, post)`; `async fail(job_id, error, status="failed")`; `async cancel_inactive(channel_id)`.
- `order_key` helper: `order_key_for(track, source, mode) -> int` (oldest: unix seconds; newest: negative; playlist: position).

- [ ] **Step 1: Write failing poll tests**

```python
@pytest.mark.asyncio
async def test_first_poll_enqueues_backfill(db, fake_client):
    poller = SpotifyPoller(db, fake_client, settings)
    result = await poller.poll(channel_id=200)
    assert result.enqueued == 2
    rows = await db.fetch_all("select kind, status from jobs")
    assert {r["kind"] for r in rows} == {"backfill"}

@pytest.mark.asyncio
async def test_second_poll_enqueues_steady(db, fake_client):
    await poller.poll(200)
    await db.execute("update jobs set status='done'")
    await fake_client.add_track(new_track)
    result = await poller.poll(200)
    kinds = [r["kind"] for r in await db.fetch_all("select kind from jobs where status='pending'")]
    assert kinds == ["steady"]

@pytest.mark.asyncio
async def test_removed_sources_cancel_pending(db, fake_client):
    await poller.poll(200)
    await fake_client.remove_all_sources()
    await poller.poll(200)
    assert await db.scalar("select count(*) from jobs where status='cancelled'") == 2
```

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_poll.py -q`  
Expected: FAIL because `poll.py`/`queue.py` are missing.

- [ ] **Step 3: Implement `poll.py` and `queue.py`**

`poll` fetches liked + every `PLAYLIST_IDS` playlist; upserts `tracks` and `track_sources` with `position` and `added_at`; collects seen keys; calls `db.deactivate_missing_sources(channel_id, seen)`; queries active tracks without a `posts` row in the channel; for each without an active job, enqueue:
- if `initial_sync_completed:<channel_id>` is false → `backfill`;
- else → `steady`.
After enqueue, set `initial_sync_completed:<channel_id>` to `"1"` in the same transaction. `order_key_for` uses `BACKFILL_ORDER`: oldest = `int(datetime.fromisoformat(track.added_at).timestamp())`, newest = negative, playlist = `source.position`. Missing `added_at` uses `now`. `upsert_track` preserves the earliest non-null `added_at` across sources (liked + playlists), so `oldest` is stable and chronological; add a multi-source test with liked 2019 + playlist 2024.
`JobQueue.claim` uses `BEGIN IMMEDIATE` and the SQL from spec §12 with `channel_id` and optional `kind`; returns `Job` or `None`. `complete` inserts the post and marks job done in one transaction. `fail` sets status/error/attempts and `available_at` for retry. `cancel_inactive` sets pending scheduled jobs to `cancelled` when the track has no active sources. `enqueue_manual` inserts; on `IntegrityError` for either unique key (`channel_id,spotify_id` or `channel_id,file_unique_id`), selects the existing job, raises `priority` to 100, and returns its id.

- [ ] **Step 4: Write failing queue tests**

```python
@pytest.mark.asyncio
async def test_manual_has_priority(queue, db):
    await queue.enqueue_scheduled(200, track_a, "backfill", 1)
    await queue.enqueue_manual(200, "sp", None, "file-1", raw_chat_id=200, raw_message_id=5)
    job = await queue.claim(200)
    assert job.kind == "manual"
    assert job.raw_message_id == 5

@pytest.mark.asyncio
async def test_claim_is_atomic(queue, db):
    a = await queue.claim(200)
    b = await queue.claim(200)
    assert a is not None
    assert b is None
```

- [ ] **Step 5: Implement DB helpers needed by poll/queue**

Add `deactivate_missing_sources(channel_id, seen)` (marks `track_sources.active=0` for keys not in `seen`), `active_tracks_without_post(channel_id)`, `enqueue_job(...)`, `claim_job(...)`, `cancel_inactive_jobs(...)`. Use `INSERT ... ON CONFLICT(channel_id, spotify_id) DO UPDATE SET priority=MAX(...)` for jobs.

- [ ] **Step 6: Run tests and commit**

Run: `pytest tests/test_poll.py tests/test_queue.py -q`  
Expected: PASS.

```bash
git add src/spotify_bot/spotify/poll.py src/spotify_bot/queue.py src/spotify_bot/db.py tests/test_poll.py tests/test_queue.py
git commit -m "feat: Spotify polling and persistent job state machine"
```

---

### Task 4: Normalization, Matching, Coverage

**Files:**
- Create: `src/spotify_bot/spotify/normalize.py`, `src/spotify_bot/audio/analyze.py`, `src/spotify_bot/spotify/matcher.py`, `src/spotify_bot/coverage.py`
- Test: `tests/test_normalize.py`, `tests/test_analyze.py`, `tests/test_matcher.py`, `tests/test_coverage.py`

**Interfaces:**
- `normalize_text(value: str) -> str`.
- `extract_isrc(tags: Mapping[str, object]) -> str | None`; `analyze_file(path: Path, source: str = "local") -> AudioFile`.
- `MatchStep(Enum): ISRC, NORMALIZED, FUZZY`; `MatchResult(step, score, duration_diff_s, file)`.
- `match_file(track: Track, file: AudioFile) -> MatchResult | None`; `best_match(track, files) -> MatchResult | None`.
- `MissingTrack(spotify_id, title, artist, album, reason)`; `CoverageReport(total, covered, by_step, posted, missing: list[MissingTrack], target)`.
- `compute_coverage(db, channel_id, target=85, on_disk=False) -> CoverageReport`; `format_coverage(report) -> str`; `write_missing_csv(report, path) -> Path`.

- [ ] **Step 1: Write failing tests**

```python
def test_normalize_removes_feat_and_remaster():
    assert normalize_text("Daft Punk feat. Pharrell — Get Lucky (Radio Edit) [Remastered]") == "daft punk get lucky"

def test_isrc_from_id3_vorbis_mp4():
    assert extract_isrc({"TSRC": "USQE91500001"}) == "USQE91500001"
    assert extract_isrc({"isrc": "USQE91500001"}) == "USQE91500001"
    assert extract_isrc({"----:com.apple.iTunes:ISRC": [b"USQE91500001"]}) == "USQE91500001"

def test_fuzzy_requires_duration(track, audio_file):
    audio_file = replace(audio_file, duration_s=track.duration_ms / 1000 + 4)
    assert match_file(track, audio_file) is None

@pytest.mark.asyncio
async def test_coverage_breakdown(db):
    ...
    report = await compute_coverage(db, 200)
    assert report.percent == pytest.approx(66.7, abs=0.1)
    assert report.by_step[MatchStep.ISRC] == 1
```

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_normalize.py tests/test_analyze.py tests/test_matcher.py tests/test_coverage.py -q`  
Expected: FAIL.

- [ ] **Step 3: Implement normalization and ISRC extraction**

`normalize_text`: lowercase, `unidecode`, remove `feat.`, `ft.`, `featuring`, `remaster`, `remastered`, `radio edit`, punctuation, collapse spaces. Keep `live`, `acoustic`, `extended` (do not strip). `extract_isrc`: check keys case-insensitively; `TSRC`, `isrc`, `ISRC`, `----:com.apple.iTunes:ISRC`; values may be `str`, `bytes`, or list of bytes; uppercase and strip spaces. `analyze_file`: `mutagen.File(path)`; get title/artist/album/date; duration `info.length`; codec `type(file).__name__` or `file.mime`; bitrate `info.bitrate`; size `path.stat().st_size`; source arg.

- [ ] **Step 4: Implement matcher**

`match_file`:
1. If both ISRCs non-empty and equal → `MatchResult(ISRC, 100, diff, file)`.
2. If normalized artist and title both equal → `NORMALIZED` (score 100).
3. `token_set_ratio(normalize_text(f"{track.artist} {track.title}"), normalize_text(f"{file.artist} {file.title}")) >= 90` and `abs(track.duration_ms/1000 - file.duration_s) <= 3` → `FUZZY` with score.
4. Else `None`.
`best_match` picks highest step then score; stable by path.

- [ ] **Step 5: Implement coverage**

`compute_coverage`: active distinct tracks for channel; for each, find files (unless `on_disk`, ignore `deleted_at`); call `best_match`; count by step; posted count from `posts`; missing list with reason. `percent = covered/total*100`; target. `format_coverage` prints total, covered/percent, target OK/not, by step, posted, missing top 20. `write_missing_csv` writes columns from spec §7.6, using `csv.DictWriter`, UTF-8 with BOM for Excel? Use `utf-8-sig`.

- [ ] **Step 6: Run tests and commit**

Run: `pytest tests/test_normalize.py tests/test_analyze.py tests/test_matcher.py tests/test_coverage.py -q`  
Expected: PASS.

```bash
git add src/spotify_bot/spotify/normalize.py src/spotify_bot/audio/analyze.py src/spotify_bot/spotify/matcher.py src/spotify_bot/coverage.py tests/test_normalize.py tests/test_analyze.py tests/test_matcher.py tests/test_coverage.py
git commit -m "feat: matching cascade and coverage report"
```

---

### Task 5: Audio Providers and Transcode

**Files:**
- Create: `src/spotify_bot/audio/__init__.py`, `src/spotify_bot/audio/providers/__init__.py`, `base.py`, `local.py`, `ytdlp.py`, `streamrip.py`, `src/spotify_bot/audio/service.py`, `src/spotify_bot/audio/transcode.py`
- Test: `tests/test_providers.py`, `tests/test_transcode.py`, `tests/test_audio_service.py`

**Interfaces:**
- `AudioProvider(Protocol)` with `name: str`, `async acquire(track: Track) -> Path | None`.
- `LocalProvider(db)`, `YtDlpProvider(tmp_dir, cookies_file=None, timeout_s=180)`, `StreamripProvider(tmp_dir, config_path, urls_for_track: Callable[[Track], Awaitable[list[str]]] | None)`.
- `AcquiredAudio(path: Path, file: AudioFile)`; `AudioAcquirer(db, providers, inbox_dir)` with `async acquire(track) -> AcquiredAudio | None`.
- `ensure_playable_audio(src: Path, max_mb: int, target_bitrate: int = 320) -> Path`; `tag_audio(path: Path, track: Track) -> None`; `quality_label(file: AudioFile) -> str`.
- `run_command(args: list[str], timeout_s: int) -> tuple[int, str, str]` injectable for tests.

- [ ] **Step 1: Write failing provider tests**

```python
@pytest.mark.asyncio
async def test_local_provider_returns_matching_file(db, track, audio_file, tmp_path):
    await db.upsert_file(audio_file)
    provider = LocalProvider(db)
    assert await provider.acquire(track) == audio_file.path

def test_ytdlp_command_uses_search_and_cookies(tmp_path):
    p = YtDlpProvider(tmp_path, cookies_file=Path("cookies.txt"))
    args = p.build_args(track)
    assert args[0] == "yt-dlp"
    assert "ytsearch1:Tame Impala - The Less I Know the Better" in args
    assert "--cookies" in args and "cookies.txt" in args

@pytest.mark.asyncio
async def test_streamrip_skips_without_config(tmp_path, track):
    p = StreamripProvider(tmp_path, config_path=None, links=None)
    assert await p.acquire(track) is None
```

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_providers.py -q`  
Expected: FAIL.

- [ ] **Step 3: Implement providers**

`LocalProvider`: `files = await db.get_files()`; `best_match(track, files)`; return path if exists.
`YtDlpProvider.build_args`: `["yt-dlp", "--no-playlist", "--no-progress", "--extract-audio", "--audio-format", "m4a", "--audio-quality", "0", "--output", f"{tmp}/%(id)s.%(ext)s", "--print", "after_move:filepath", f"ytsearch1:{track.artist} - {track.title}"]`; add `--cookies <path>` if set. `acquire` creates a temp dir, runs `run_command`, parses last stdout line as path, returns if file exists; validates duration/title in `AudioAcquirer`, not here.
`StreamripProvider`: if no config or no `urls_for_track`, return None. For platform URLs from Odesli (`tidal`, `qobuz`, `deezer` in order), run `rip --config <cfg> url <url>`; parse newest audio file in temp dir. This is best-effort; log warning on failure.
`AudioAcquirer`: existing files -> `best_match`; else for each provider: `path = await provider.acquire(track)`; if path: `file = analyze_file(path)`, `match = match_file(track, file)`; if match: `await db.upsert_file(file)`, return; else delete candidate and continue. If none, return None.
`ensure_playable_audio`: if suffix `.mp3`/`.m4a` and bitrate >=192k and size <= max, return; else ffmpeg to `.m4a` AAC 320; if still > max, re-encode 256/192/128; if still > max, raise `AudioTooLarge`.
`tag_audio`: mutagen MP3 (`TIT2`, `TPE1`, `TALB`, `TDRC`, `TSRC`), MP4 (`©nam`, `©ART`, `©alb`, `©day`, `----:com.apple.iTunes:ISRC`), Vorbis (`title`, `artist`, `album`, `date`, `isrc`). Don't fail the job if tagging fails; log warning.
`quality_label`: `AAC 320` / `MP3 320` / `AAC 256` based on codec/bitrate; unknown -> None.

- [ ] **Step 4: Write failing transcode tests**

```python
def test_quality_label():
    assert quality_label(AudioFile(..., codec="aac", bitrate=320000)) == "AAC 320"
    assert quality_label(AudioFile(..., codec="mp3", bitrate=320000)) == "MP3 320"

@pytest.mark.asyncio
async def test_acquirer_rejects_wrong_duration(db, track, tmp_path, monkeypatch):
    bad = tmp_path / "bad.m4a"
    ... create or monkeypatch analyze_file ...
    provider = FakeProvider([bad])
    acq = AudioAcquirer(db, [provider], tmp_path)
    assert await acq.acquire(track) is None
```

- [ ] **Step 5: Implement transcode and run tests**

Use `asyncio.create_subprocess_exec`; `run_command` helper with timeout. Tests monkeypatch `run_command` and `analyze_file`; skip real ffmpeg if absent. `ensure_playable_audio` returns `Path`; raises `AudioTooLarge` on limit.

Run: `pytest tests/test_providers.py tests/test_transcode.py tests/test_audio_service.py -q`  
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add src/spotify_bot/audio src/spotify_bot/audio/providers tests/test_providers.py tests/test_transcode.py tests/test_audio_service.py
git commit -m "feat: audio providers, verification, transcode"
```

---

### Task 6: Card Renderer (1440×1080, 8 chips)

**Files:**
- Create: `src/spotify_bot/card/__init__.py`, `palette.py`, `fonts.py`, `icons.py`, `cover.py`, `layout.py`, `render.py`, `scripts/vendor_material_symbols.py`
- Create/modify: `FONTS/Inter-Regular.ttf`, `Inter-Medium.ttf`, `Inter-SemiBold.ttf`, `Inter-Bold.ttf`, `FONTS/MaterialSymbolsRounded.ttf`, `FONTS/material_symbols_codepoints.json`, `FONTS/LICENSES/`
- Test: `tests/test_card_text.py`, `tests/test_card_render.py`

**Interfaces:**
- `CardData(title, artist, album, year, duration_s, explicit, cover_path, source_icon, source_name, track_position, track_number, total_tracks, disc_number, album_type, quality_label)` — define it in `card/layout.py` and re-export from `card/__init__.py` so the Task 1 `card_data` fixture and later tasks resolve it.
- `load_font(size: int, weight: str) -> ImageFont.FreeTypeFont`; `fit_title(draw, text, max_width, max_lines=2) -> tuple[font, list[str], int]`; `fit_line(draw, text, max_width, sizes) -> tuple[font, str]`.
- `draw_icon(draw, name: str, x, y, size, color) -> None`.
- `chip_labels(data: CardData) -> list[tuple[str, str]]` — 8 labels in render order; omits missing data.
- `async fetch_cover(track: Track, http: httpx.AsyncClient, cache_dir: Path) -> Path | None` — cache `<spotify_id>.jpg`; no network if cached; errors return None.
- `render_card(data: CardData, fonts_dir: Path, out: Path) -> Path`; `render_dry_run(fonts_dir: Path, out_dir: Path, fixtures: list[CardData] | None = None) -> list[Path]`.

- [ ] **Step 1: Write failing text tests**

```python
def test_fit_title_two_lines():
    img = Image.new("RGB", (100, 100))
    d = ImageDraw.Draw(img)
    f, lines, size = fit_title(d, "The Less I Know the Better", 712)
    assert len(lines) <= 2
    assert 44 <= size <= 64
    assert all(d.textlength(line, font=f) <= 712 * 2 for line in lines)  # draw at 2x

def test_chip_omits_missing_data():
    data = CardData(..., explicit=False, quality_label=None, album_type=None, ...)
    labels = chip_labels(data)
    assert "explicit" not in labels
    assert "AAC 320" not in labels
```

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_card_text.py -q`  
Expected: FAIL.

- [ ] **Step 3: Implement palette, fonts, icons, layout**

Use `docs/preview/card-mockup.png` as visual target. Canvas 1440×1080 at 2x, downsample LANCZOS. Palette constants from spec §9.2. Card: inset 24, radius 48, white surface, border `#B6C8E5`. Cover 520×520 at (80,104), radius 32, white matte 6, halo periwinkle. Eyebrow "сейчас играет" 26 `#2060A4`. Title at (648,152), max width 712, 64→44. Artist at 40→32, one line. Chips:
- under cover at (80,680): `year`, `duration`, `explicit` (if true), `quality_label` (if not None);
- right at (648, artist_bottom+48) and second row +64: album type, `трек N`, `N треков`, `диск N`; omit missing, reflow.
Chip: h54, pad18, icon26, gap8, font26, bg `#EDF1FB`, text `#183355`, icon `#2060A4`.
Panel at (80,780) w1280 h120, mint; left heart + source 34; right `трек №N` 30 primary.
Footer at (80,1000) `yui.fm` 28; right `@yunakiya` 24.
Decor: periwinkle blob top-right, mint wave bottom-left, sparkles; clipped to card; no shadows.
`draw_icon`: load Material Symbols font and codepoints JSON; map `favorite`, `queue_music`, `download`, `calendar_today`, `schedule`, `explicit`, `album`, `music_note`, `graphic_eq`; fallback to simple vector shapes if font/glyph missing. The fallback is allowed; the design's visual target is the mockup.

`fetch_cover`: if `track.cover_url` empty -> None; if `cache_dir/<spotify_id>.jpg` exists -> return; else `GET cover_url` with 10s timeout, write bytes atomically, return path; on HTTP error/log -> None.

- [ ] **Step 4: Vendor fonts and icons**

`scripts/vendor_material_symbols.py` downloads the official variable font `https://github.com/google/material-design-icons/raw/master/variablefont/MaterialSymbolsRounded%5BFILL%2CGRAD%2Copsz%2Cwght%5D.ttf` and `codepoints` from the same repo, writes `FONTS/material_symbols_codepoints.json` with the needed names, and copies the Apache 2.0 license. Inter static TTF: download OFL Inter 4.x static Regular/Medium/SemiBold/Bold from Google Fonts or copy the existing static files from `F:\projects\bots\business-message-watcher` if available; commit `FONTS/LICENSES/Inter-OFL.txt`, `MaterialSymbols-Apache-2.0.txt`. The script is build-time only; runtime reads local files. If the script cannot download, vendor the files manually from the official repos; tests only require the files to exist.

- [ ] **Step 5: Write failing render tests**

```python
def test_render_size_and_palette(tmp_path, card_data):
    out = render_card(card_data, FONTS_DIR, tmp_path / "card.png")
    img = Image.open(out).convert("RGB")
    assert img.size == (1440, 1080)
    assert all(abs(a - b) <= 3 for a, b in zip(img.getpixel((10, 10)), (249, 249, 255)))
    assert all(abs(a - b) <= 3 for a, b in zip(img.getpixel((40, 40)), (255, 255, 255)))

def test_render_dry_run_three_pngs(tmp_path):
    paths = render_dry_run(FONTS_DIR, tmp_path)
    assert len(paths) == 3
    assert all(Image.open(p).size == (1440, 1080) for p in paths)

@pytest.mark.asyncio
async def test_cover_cache(tmp_path, respx_mock, track):
    respx_mock.get(track.cover_url).mock(return_value=httpx.Response(200, content=b"jpeg"))
    p1 = await fetch_cover(track, httpx.AsyncClient(), tmp_path)
    p2 = await fetch_cover(track, httpx.AsyncClient(), tmp_path)
    assert p1 == p2 and p1.read_bytes() == b"jpeg"
```

- [ ] **Step 6: Run tests and commit**

Run: `pytest tests/test_card_text.py tests/test_card_render.py -q`  
Expected: PASS. Also run `python -m spotify_bot render --dry-run --out STATE/preview` after Task 11; for now call `render_dry_run`.

```bash
git add src/spotify_bot/card scripts/vendor_material_symbols.py FONTS tests/test_card_text.py tests/test_card_render.py
git commit -m "feat: 4:3 card renderer with eight chips"
```

---

### Task 7: Telegram Sender, Caption, Odesli

**Files:**
- Create: `src/spotify_bot/telegram/__init__.py`, `links.py`, `sender.py`
- Test: `tests/test_links.py`, `tests/test_sender.py`

**Interfaces:**
- `PlatformLinks(spotify: str | None, apple_music: str | None, youtube_music: str | None, tidal: str | None = None, qobuz: str | None = None, deezer: str | None = None)`.
- `async fetch_platform_links(spotify_url: str, http: httpx.AsyncClient) -> PlatformLinks`.
- `build_caption(track: Track, links: PlatformLinks, has_spotify: bool = True) -> str`.
- `TelegramSender(bot: Bot, http, settings)` with `async send_post(channel_id, card_path, audio_path, cover_path, track, raw_chat_id=None, raw_message_id=None, on_photo_sent: Callable[[int], Awaitable[None]] | None = None) -> PostLink`; `async delete_message(channel_id, message_id)`; `async post_url(channel_id, message_id) -> str`; `async notify_owner(text)`.
- `format_post_link(chat_id: int, username: str | None, message_id: int) -> str`.
- `PostLink(photo_message_id, audio_message_id, url)`.

- [ ] **Step 1: Write failing link/caption tests**

```python
@pytest.mark.asyncio
async def test_odesli_links(respx_mock):
    respx_mock.get("https://api.song.link/v1-alpha.1/links").mock(
        return_value=httpx.Response(200, json={"linksByPlatform": {
            "spotify": {"url": "https://open.spotify.com/track/x"},
            "appleMusic": {"url": "https://music.apple.com/x"},
            "youtubeMusic": {"url": "https://music.youtube.com/x"},
        }})
    )
    links = await fetch_platform_links("https://open.spotify.com/track/x", httpx.AsyncClient())
    assert links.apple_music == "https://music.apple.com/x"

def test_caption_omits_missing_platforms(track):
    text = build_caption(track, PlatformLinks("https://spotify", None, None))
    assert "Spotify" in text
    assert "Apple Music" not in text
    assert "YouTube Music" not in text
```

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_links.py tests/test_sender.py -q`  
Expected: FAIL.

- [ ] **Step 3: Implement `links.py`**

Odesli URL `https://api.song.link/v1-alpha.1/links?url=<encoded spotify url>`; timeout 5s; on any error return `PlatformLinks(spotify_url, None, None)`. Map keys `spotify`, `appleMusic`, `youtubeMusic`, `tidal`, `qobuz`, `deezer` (the last three are for the streamrip provider, not the caption). Caption HTML:
```
{escape(title)} — {escape(artist)}
{escape(album)} · {year} · {duration}

<a href="...">Spotify</a> · <a href="...">Apple Music</a> · <a href="...">YouTube Music</a>
```
If no Spotify, line `без Spotify`. Append `\u2063` marker. `format_post_link`: public channel with username → `https://t.me/<username>/<message_id>`; private → `https://t.me/c/<str(abs(chat_id)) without leading 100>/<message_id>`. Tests cover both. `post_url` calls `bot.get_chat(channel_id)` once, caches `username`, and delegates to `format_post_link`; `ManualIngest` uses it for the duplicate DM.

- [ ] **Step 4: Write failing sender tests**

```python
@pytest.mark.asyncio
async def test_send_order_and_raw_delete(fake_bot, sender, tmp_path):
    result = await sender.send_post(200, card, audio, cover, track, raw_chat_id=200, raw_message_id=5)
    assert fake_bot.calls[:2] == ["send_photo", "send_audio"]
    assert fake_bot.calls[-1] == "delete_message"
    assert result.photo_message_id == 10
    assert result.audio_message_id == 11

@pytest.mark.asyncio
async def test_audio_failure_deletes_photo(fake_bot, sender, ...):
    fake_bot.fail_on = "send_audio"
    with pytest.raises(SendError):
        await sender.send_post(...)
    assert "delete_message" in fake_bot.calls
```

- [ ] **Step 5: Implement `sender.py`**

`send_post`:
1. Build caption; fetch links best-effort.
2. `send_photo(chat_id=channel_id, photo=FSInputFile(card_path), caption=caption, parse_mode=HTML)`; if `on_photo_sent`, `await on_photo_sent(photo.message_id)` before audio (for orphan cleanup).
3. Generate thumbnail 320×320 JPEG `<200KB` from `cover_path` (Pillow) in `STATE/tmp`; if `cover_path` is None, omit `thumbnail`. `send_audio(chat_id=channel_id, audio=FSInputFile(audio_path), performer=track.artist, title=track.title, duration=track.duration_ms//1000, thumbnail=FSInputFile(thumb) if thumb else None, reply_parameters=ReplyParameters(message_id=photo.message_id))`.
4. On audio failure: `delete_message(channel_id, photo.message_id)`; raise `SendError` (the orphan key is cleared by `PublishService` on failure after delete).
5. On success: if `raw_message_id`, `delete_message(raw_chat_id, raw_message_id)`; return `PostLink` with `format_post_link`.
`notify_owner` uses `bot.send_message(settings.tg_owner_id, text)`; catch/log, never raise.
`delete_message` catches "message to delete not found" and logs.

- [ ] **Step 6: Run tests and commit**

Run: `pytest tests/test_links.py tests/test_sender.py -q`  
Expected: PASS.

```bash
git add src/spotify_bot/telegram/__init__.py src/spotify_bot/telegram/links.py src/spotify_bot/telegram/sender.py tests/test_links.py tests/test_sender.py
git commit -m "feat: Telegram sender, caption, Odesli links"
```

---

### Task 8: Manual Drops and Downloader

**Files:**
- Create: `src/spotify_bot/telegram/download.py`, `src/spotify_bot/telegram/manual.py`
- Test: `tests/test_manual.py`

**Interfaces:**
- `IngestRequest(channel_id, message_id, update_id, text, audio_file_id, document_file_id, file_unique_id, mime_type, file_name)`.
- `IngestOutcome(status: Literal["queued","duplicate","failed","ignored"], spotify_id, message)`.
- `extract_spotify_track_id(text: str | None) -> str | None`.
- `FileTooLarge(Exception)`; `TelegramFileDownloader(bot, settings)` with `async download(file_id, file_unique_id, file_name) -> Path`.
- `ManualIngest(db, settings, spotify, downloader, queue, sender)` with `async handle(req: IngestRequest) -> IngestOutcome`.

- [ ] **Step 1: Write failing tests**

```python
def test_extract_track_id():
    assert extract_spotify_track_id("https://open.spotify.com/track/abc?si=1") == "abc"
    assert extract_spotify_track_id("spotify:track:abc") == "abc"
    assert extract_spotify_track_id("no link") is None

@pytest.mark.asyncio
async def test_text_link_uses_ingest_key(db, manual, fake_spotify):
    req = IngestRequest(channel_id=200, message_id=7, update_id=1, text="https://open.spotify.com/track/abc", ...)
    out = await manual.handle(req)
    assert out.status == "queued"
    assert await db.get_state("manual:200:7") is None  # ingest row, not state
    assert await db.scalar("select count(*) from manual_ingest where ingest_key='200:7'") == 1

@pytest.mark.asyncio
async def test_replay_is_ignored(db, manual):
    await manual.handle(req)
    out = await manual.handle(req)
    assert out.status == "ignored"

@pytest.mark.asyncio
async def test_duplicate_deletes_raw_and_dms(...):
    ... post exists for spotify_id ...
    out = await manual.handle(req)
    assert out.status == "duplicate"
    assert fake_sender.deleted == [(200, 7)]

@pytest.mark.asyncio
async def test_public_api_oversize_keeps_raw(monkeypatch, manual, fake_sender):
    monkeypatch.setattr(manual.settings, "use_local_bot_api", False)
    monkeypatch.setattr(manual.downloader, "download", AsyncMock(side_effect=FileTooLarge("big")))
    out = await manual.handle(file_req)
    assert out.status == "failed"
    assert fake_sender.deleted == []           # raw post preserved
    assert "слишком" in fake_sender.dm_text.lower()
```

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_manual.py -q`  
Expected: FAIL.

- [ ] **Step 3: Implement downloader**

`TelegramFileDownloader.download`: `file = await bot.get_file(file_id)`; if `settings.use_local_bot_api` and `Path(file.file_path).exists()` -> copy to `INBOX/<file_unique_id><suffix>`; else `await bot.download_file(file.file_path, destination)`. Enforce `settings.download_limit_mb`; raise `FileTooLarge`. Use a safe suffix from `file_name`/`file.file_path`, default `.bin`. Create `INBOX` with `mkdir(parents=True, exist_ok=True)`.

- [ ] **Step 4: Implement manual ingest**

`handle`:
1. `ingest_key = f"{req.channel_id}:{req.message_id}"`; `ManualIngest` row; `record_manual_ingest`; if false -> `ignored`.
2. Extract Spotify ID from `req.text` or caption (caller passes caption as text).
3. If link: `track = await spotify.get_track(id)`; `await db.upsert_track(track)` (the manual job FK requires the tracks row); if file also present, download and use as file; if only link, `file_path=None`.
4. If no link and file: download; `file = analyze_file(path)`; `track = await spotify.search_track(file.isrc, file.title or "", file.artist or "", int(file.duration_s * 1000))`. If no match, `track=None` and post by file tags with «без Spotify» (manual only). This is the only path that creates a manual post without Spotify.
5. Duplicate check: `post = await db.get_post(channel_id, spotify_id=track.spotify_id if track else None, file_unique_id=req.file_unique_id)`; if found -> `link = await sender.post_url(post.channel_id, post.photo_message_id)`, delete raw, DM «уже было + <link>», mark duplicate.
6. Enqueue manual job: `await queue.enqueue_manual(channel_id, track.spotify_id if track else None, file_path, req.file_unique_id, raw_chat_id=channel_id, raw_message_id=req.message_id)`; set manual_ingest status queued; return.
7. On error: set failed; DM; raw stays; return failed.
- File+link duration check: `PublishService` analyzes the file and compares to Spotify; if `abs(duration - track.duration_ms/1000) > 3`, fail the job, DM, keep raw (Task 9).

- [ ] **Step 5: Run tests and commit**

Run: `pytest tests/test_manual.py -q`  
Expected: PASS.

```bash
git add src/spotify_bot/telegram/download.py src/spotify_bot/telegram/manual.py tests/test_manual.py
git commit -m "feat: manual channel drops and downloader"
```

---

### Task 9: Publish Service, Scheduler, Backup, Health

**Files:**
- Create: `src/spotify_bot/publish.py`, `src/spotify_bot/scheduler.py`, `src/spotify_bot/backup.py`, `src/spotify_bot/telegram/health.py`
- Test: `tests/test_publish.py`, `tests/test_scheduler.py`, `tests/test_backup.py`

**Interfaces:**
- `PublishService(db, acquirer, renderer, sender, settings, http)` with `async publish_job(job: Job) -> Post`; `track_from_file(file: AudioFile) -> Track`.
- `Scheduler(db, queue, publish, poller, settings, health: HealthState, clock=time.time)` with `async publish_tick()`, `async poll_tick()`, `async backup_tick()`, `async cleanup_tick()`, `start()`, `shutdown()`; every tick updates `health.last_tick_at`.
- `backup_database(db_path: Path, backup_dir: Path, keep: int = 7) -> Path`.
- `HealthState(last_tick_at: float | None = None, last_error: str | None = None)`; `create_health_app(state: HealthState) -> web.Application`.

- [ ] **Step 1: Write failing publish tests**

```python
@pytest.mark.asyncio
async def test_publish_photo_audio_then_post(db, job, fake_services):
    post = await service.publish_job(job)
    assert fake_sender.calls == ["send_photo", "send_audio", "delete_message"]
    assert post.photo_message_id == 10
    assert await db.get_state("last_publish") is not None

@pytest.mark.asyncio
async def test_audio_failure_leaves_raw(db, job, fake_services):
    fake_sender.fail_on = "send_audio"
    with pytest.raises(SendError):
        await service.publish_job(job)
    assert await db.scalar("select status from jobs where id=?", (job.id,)) == "failed"
    assert fake_sender.deleted_raw is False
```

- [ ] **Step 2: Implement `publish.py`**

`publish_job`:
1. Load track by `job.spotify_id`; if None, `file = analyze_file(job.file_path)` and `track = track_from_file(file)` with `spotify_id=""`, `spotify_url=None`, `isrc=file.isrc`; `source=None`.
2. Acquire/verify audio: if `job.file_path`, analyze + match (if track has Spotify id); if mismatch >3s, fail. Else `acquired = await acquirer.acquire(track)`; if `None`, fail; `audio_source = acquired.path` (an `AcquiredAudio`, not a path).
3. `post_key = f"spotify:{track.spotify_id}" if track.spotify_id else f"file:{job.file_unique_id}"`; `transcoded = await ensure_playable_audio(audio_source, max_mb=settings.upload_limit_mb)`; if `settings.keep_audio`: `safe_key = post_key.replace(":", "_")`; `audio_path = settings.inbox_dir / f"{safe_key}{transcoded.suffix}"`; `shutil.move(transcoded, audio_path)`; `await db.upsert_file(replace(analyze_file(audio_path), matched_spotify_id=track.spotify_id or None, source="local"))`; else `audio_path = transcoded`. `final_file = analyze_file(audio_path)`; `tag_audio(audio_path, track)`.
4. `source = await db.get_primary_source(track.spotify_id) if track.spotify_id else None`; `post_position = source.position if source and source.position else await db.count_posts(channel_id) + 1`; `source_icon` = `favorite` for liked, `queue_music` for playlist, `download` for manual/none; `source_name` = `source.collection_name` or «Из канала»; `cover = await fetch_cover(track, http, settings.state_dir / "cache" / "covers")`.
5. `CardData(title=track.title, artist=track.artist, album=track.album, year=track.year, duration_s=track.duration_ms//1000, explicit=track.explicit, cover_path=cover, source_icon=..., source_name=..., track_position=post_position, track_number=track.track_number, total_tracks=track.total_tracks, disc_number=track.disc_number, album_type=track.album_type, quality_label=quality_label(final_file))`.
6. `render_card(...)`; define `async def mark_orphan(mid): await db.set_state(f"orphan_photo:{job.id}", f"{channel_id}:{mid}")`; `link = sender.send_post(card_path=..., audio_path=..., cover_path=cover, ..., on_photo_sent=mark_orphan)`; `post_key = f"spotify:{track.spotify_id}" if track.spotify_id else f"file:{job.file_unique_id}"`; `post = Post(channel_id=channel_id, post_key=post_key, spotify_id=track.spotify_id or None, file_unique_id=job.file_unique_id, card_path=..., photo_message_id=link.photo_message_id, audio_message_id=link.audio_message_id, posted_at=utcnow_iso())`.
7. `queue.complete(job.id, post)`; clear `orphan_photo:<job.id>`; if `job.raw_message_id` is not None, `UPDATE manual_ingest SET status='posted' WHERE ingest_key=f"{channel_id}:{job.raw_message_id}"`; DM "готово + ссылка" with `link.url` best-effort.
8. On exception: delete any orphan photo (state), clear state, `queue.fail`; set the same `manual_ingest` row `status='failed'`; DM error; re-raise for tests or log.

- [ ] **Step 3: Write failing scheduler tests**

```python
@pytest.mark.asyncio
async def test_backfill_every_10_minutes(db, queue, clock):
    ... one backfill job ...
    await scheduler.publish_tick(); assert publish.calls == 1
    clock.advance(9 * 60); await scheduler.publish_tick(); assert publish.calls == 1
    clock.advance(1 * 60); await scheduler.publish_tick(); assert publish.calls == 2

@pytest.mark.asyncio
async def test_steady_waits_for_backfill_drain(...):
    ... backfill + steady ...
    clock.advance(3 * 3600)
    await scheduler.publish_tick()
    assert publish.kinds == ["backfill"]

@pytest.mark.asyncio
async def test_manual_bypasses_cadence(...):
    ... manual job ...
    await scheduler.publish_tick()
    assert publish.kinds == ["manual"]

@pytest.mark.asyncio
async def test_cleanup_deletes_orphan_photo(db, scheduler, fake_sender):
    await db.set_state("orphan_photo:7", "200:10")
    await scheduler.cleanup_tick()
    assert fake_sender.deleted == [(200, 10)]
    assert await db.get_state("orphan_photo:7") is None
```

- [ ] **Step 4: Implement scheduler**

`publish_tick`:
1. `job = await queue.claim(channel_id, kind="manual")`; if job: publish; return.
2. If `now - last_backfill_at >= BACKFILL_INTERVAL_MIN*60`: `job = await queue.claim(channel_id, kind="backfill")`; if job: publish, set `last_backfill_at=now`; return.
3. If `now - last_steady_at >= STEADY_INTERVAL_H*3600`: `job = await queue.claim(channel_id, kind="steady")`; if job: publish, set `last_steady_at=now`.
State in `runtime_state` keyed by channel. `start()` creates `AsyncIOScheduler(timezone=settings.tz)` with `publish_tick` every 60s, `poll_tick` every `spotify_poll_interval_min`, `backup_tick` at 03:30, `cleanup_tick` at 04:00; `max_instances=1`, `coalesce=True`, `misfire_grace_time=60`.
`poll_tick`: `poller.poll(active_channel_id)`, set `last_poll_at`, catch/log, DM on repeated failure.
`backup_tick`: `backup_database(settings.db_path, state_dir/"backup", keep=7)`, set `last_backup_at`.
`cleanup_tick`: reset `processing` jobs older than 10 minutes to `pending`; requeue `failed`/`missing` jobs whose `available_at <= now` to `pending` (daily retry contract for transient failures and missing audio); delete `STATE/tmp` older than 1 day; orphan photo cleanup: for each `runtime_state` key `orphan_photo:*`, parse `channel_id:message_id`, call `sender.delete_message`, then delete the state key; reconcile stale `manual_ingest` rows: `status='queued'`, older than 10 minutes, no matching job by `raw_chat_id/raw_message_id` → `status='failed'` + owner DM «перекинь ещё раз». Run the same reconciliation at startup. `PublishService` sets the orphan key via the `on_photo_sent` callback after `send_photo` and clears it after success; on audio failure it deletes the photo immediately and clears the key. This is the crash-after-photo recovery.

`backup_database`: use `sqlite3.Connection.backup` in a thread; filename `spotify-YYYYMMDD.sqlite3`; delete older than 7 by mtime. Test creates 8 files, calls, asserts 7.
`health`: aiohttp `GET /healthz` returns 200 if `last_tick_at` within 300s and no fatal error, else 503; JSON `{"ok": true, "last_tick_at": ...}`. Test with `aiohttp.test_utils`.

- [ ] **Step 5: Run tests and commit**

Run: `pytest tests/test_publish.py tests/test_scheduler.py tests/test_backup.py -q`  
Expected: PASS.

```bash
git add src/spotify_bot/publish.py src/spotify_bot/scheduler.py src/spotify_bot/backup.py src/spotify_bot/telegram/health.py tests/test_publish.py tests/test_scheduler.py tests/test_backup.py
git commit -m "feat: publish service, scheduler, backup, health"
```

---

### Task 10: Bot Wiring, Docker, Local Bot API

**Files:**
- Create: `src/spotify_bot/telegram/bot.py`, modify `src/spotify_bot/__main__.py`, `Dockerfile`, `docker-compose.yml`, `compose.public-api.yml`, `docs/RUNBOOK.md`
- Test: `tests/test_wiring.py`

**Interfaces:**
- `create_dispatcher(settings, manual) -> Dispatcher`; `run_bot(settings) -> None`.
- `channel_post` handler: filters `settings.active_channel_id`; ignores own posts (`via_bot.id == bot.id`, `from.id == bot.id`, caption marker `\u2063`); builds `IngestRequest` from `message.audio`/`document`/`text`/`caption`; calls `manual.handle`; logs outcome.
- `run_bot`: configure logging, connect DB, migrate, create `httpx.AsyncClient`, `SpotifyAuth`, `SpotifyClient`, `SpotifyPoller`, providers, acquirer, renderer, sender, queue, publish, scheduler, health app, dispatcher; poll once; start scheduler; start health; `dp.start_polling`.

- [ ] **Step 1: Write failing wiring test**

```python
def test_dispatcher_has_channel_post(settings, manual):
    dp = create_dispatcher(settings, manual)
    assert any(h.callback.__name__ == "on_channel_post" for h in dp.channel_post.handlers)
```

- [ ] **Step 2: Implement wiring**

`create_dispatcher` uses `Dispatcher()` and registers `@dp.channel_post()`; filter function checks channel ID and marker. `run_bot` starts all services; use `asyncio.gather` for scheduler/health; `dp.start_polling(bot)`. On startup, `bot.get_me()` and `get_chat_member` check admin rights; log/DM. `notify_owner` on fatal.

Wiring for the provider chain: `LocalProvider(db)`, `StreamripProvider(STATE/tmp, streamrip_config, urls_for_track)`, `YtDlpProvider(STATE/tmp, settings.ytdlp_cookies_file)`. `urls_for_track(track)` returns `[]` if no `spotify_url`; otherwise `links = await fetch_platform_links(track.spotify_url, http)` and `[u for u in (links.tidal, links.qobuz, links.deezer) if u]`. Order follows `settings.provider_order`. Construct `SpotifyClient(http, auth.ensure_token)`; `TokenProvider` force-refresh is handled inside the client on 401.

- [ ] **Step 3: Write Docker files**

`Dockerfile`:
```
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl && rm -rf /var/lib/apt/lists/*
# install Deno (pinned) for yt-dlp
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh
WORKDIR /app
COPY pyproject.toml ./
RUN pip install --no-cache-dir -e ".[audio]"
COPY src ./src
COPY FONTS ./FONTS
COPY docker-entrypoint.sh ./
USER 1000
ENTRYPOINT ["python","-m","spotify_bot"]
CMD ["run"]
```
Use a non-root user `app`; create. The `pip install -e` before copying `src` fails because package not present; copy `src` before install or use `pip install .` after copy. Plan: copy `pyproject.toml`, `src`, `FONTS`, then `pip install --no-cache-dir ".[audio]"`. Fine.
`docker-compose.yml`:
- `bot`: build, env_file, volumes `./INBOX:/data/inbox`, `./STATE:/data/state`, `./FONTS:/app/FONTS:ro`, `restart: unless-stopped`, healthcheck curl.
- `telegram-bot-api`: image `tdlib/telegram-bot-api:latest`, command `--local --api-id=${TELEGRAM_API_ID} --api-hash=${TELEGRAM_API_HASH} --http-port=8081`, volume `./STATE/telegram-bot-api:/var/lib/telegram-bot-api`, restart.
- `bot` depends_on? Add `depends_on: [telegram-bot-api]` only when local; compose can't conditional. Use `depends_on` always; if public fallback, `docker compose up -d bot` starts only bot. Fine.
- `compose.public-api.yml`: override `USE_LOCAL_BOT_API=false`, remove `telegram-bot-api`? Compose override can set env; service still runs if `up` all. The runbook says `docker compose up -d bot` for public. Fine.
- `MAX_UPLOAD_MB=2000`.
- `TELEGRAM_API_ID/HASH` in `.env`.

- [ ] **Step 4: Write runbook**

`docs/RUNBOOK.md`: prerequisites (BotFather, bot admin, channel IDs, Spotify app redirect, my.telegram.org api_id/hash), first run `docker compose run --rm bot auth`, `coverage`, `backfill --dry-run`, `up -d`, logs, health, backup, prod switch, rollback, local API logOut, old prod posts cleanup.

- [ ] **Step 5: Run tests and commit**

Run: `pytest tests/test_wiring.py -q`; `docker compose config` (if Docker installed) or `python -c` YAML parse. Expected: PASS/config valid.

```bash
git add src/spotify_bot/telegram/bot.py src/spotify_bot/__main__.py Dockerfile docker-compose.yml compose.public-api.yml docs/RUNBOOK.md tests/test_wiring.py
git commit -m "feat: bot wiring, Docker, local Bot API runbook"
```

---

### Task 11: CLI Commands, Dry-Run, Doctor

**Files:**
- Modify: `src/spotify_bot/cli.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- `bot auth` — run PKCE flow; print URL; prompt redirect URL/code; `exchange_code` then persist via `SpotifyAuth.save_tokens` (or `set_auth`) so the refresh token survives restart.
- `bot poll` — poll once, print `PollResult`.
- `bot scan` — scan `INBOX` files, `analyze_file`, upsert; print count.
- `bot coverage [--fetch] [--csv] [--json] [--on-disk]` — print report; `--fetch` runs acquirer for missing; `--csv` writes `STATE/reports/missing.csv`; `--json` prints JSON.
- `bot backfill --dry-run [--limit N]` — render N cards without sending.
- `bot render --dry-run [<file|url>] [--out DIR]` — 3 PNG or one+2 variants.
- `bot publish --once [--dry-run] [--spotify ID|URL]` — publish one; `--spotify` selects/creates a manual-like job.
- `bot doctor` — checks env, dirs, fonts, ffmpeg, yt-dlp, Deno, DB, channel admin, disk.
- `bot backup` — backup DB.
- `bot run` — call `run_bot`.

- [ ] **Step 1: Write failing CLI tests**

```python
def test_coverage_command(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "build_context", lambda: FakeContext(...))
    result = CliRunner().invoke(app, ["coverage", "--json"])
    assert result.exit_code == 0
    assert '"percent"' in result.output

def test_render_dry_run_three(monkeypatch, tmp_path):
    result = CliRunner().invoke(app, ["render", "--dry-run", "--out", str(tmp_path)])
    assert result.exit_code == 0
    assert len(list(tmp_path.glob("*.png"))) == 3
```

- [ ] **Step 2: Implement context builder**

`build_context()` creates Settings, Database, HTTP client, Spotify auth/client, providers, acquirer, renderer, sender. For commands that don't need Telegram, avoid creating a Bot. `doctor` uses a fake/no network; channel admin check optional if token present.

- [ ] **Step 3: Implement commands with output**

`coverage` output exactly:
```
Spotify tracks: N
Covered: M (P%)  target: 85% — OK/NOT OK
  ISRC: ...
  normalized: ...
  fuzzy: ...
Posted: ...
Missing: ...
Top missing:
  1. ...
```
`backfill --dry-run` prints paths. `render --dry-run` prints paths and writes 3 PNGs. `publish --once` calls `publish_job`; `--dry-run` renders only. `doctor` prints `[ok]/[fail]` lines; exit 1 on fail.

- [ ] **Step 4: Run tests and commit**

Run: `pytest tests/test_cli.py -q`; `python -m spotify_bot --help`. Expected: PASS.

```bash
git add src/spotify_bot/cli.py tests/test_cli.py
git commit -m "feat: CLI commands, dry-run, doctor"
```

---

### Task 12: Integration Pipeline, Gates, Runbook Check

**Files:**
- Create: `tests/integration/test_pipeline.py`, `scripts/gates.ps1`, `scripts/gates.sh`, `docs/RUNBOOK.md` (update)
- Test: `tests/integration/test_pipeline.py`

**Interfaces:**
- Uses Task 1–11 components; no new public interfaces.

- [ ] **Step 1: Write failing integration test**

```python
@pytest.mark.asyncio
async def test_full_pipeline_once(tmp_path, fake_spotify, fake_telegram, fixture_audio):
    # temp DB, settings, poller, queue, acquirer, renderer, sender, publish
    await poller.poll(200)
    job = await queue.claim(200)
    post = await publish.publish_job(job)
    assert post.photo_message_id == 10
    assert fake_telegram.calls == ["send_photo", "send_audio", "delete_message"]
    assert await db.get_post(200, spotify_id=job.spotify_id) is not None

@pytest.mark.asyncio
async def test_test_channel_post_does_not_block_prod(...):
    # post same spotify_id in test, then prod; assert prod post allowed
```

- [ ] **Step 2: Implement integration test fixtures**

Use `respx` for Spotify/Odesli; `AsyncMock` for Telegram bot; a fixture audio file generated with `ffmpeg` if available or a committed `tests/fixtures/sample.mp3`; a fixture cover PNG. The test uses `tmp_path` for STATE/INBOX and `FONTS`.

- [ ] **Step 3: Add gate scripts**

`scripts/gates.ps1`:
```powershell
$ErrorActionPreference = "Stop"
ruff check .
mypy .
pytest -q
python -m spotify_bot render --dry-run --out STATE/preview
```
`scripts/gates.sh` same with bash. The script exits nonzero on failure. The plan says do not leave a failing branch; report full error.

- [ ] **Step 4: Update RUNBOOK with manual test-channel checklist**

Include:
- `bot doctor`
- `bot coverage`
- `bot backfill --dry-run --limit 3`
- test channel: mp3 drop, flac drop, Spotify link, duplicate, restart.
- `PROD_ENABLED=false` until sign-off; clear old prod posts; `PROD_ENABLED=true`; `bot publish --once`; one live post.
- Rollback: `PROD_ENABLED=false`, restart; delete bot posts if needed.

- [ ] **Step 5: Run gates and commit**

Run: `scripts/gates.ps1` (Windows) or `bash scripts/gates.sh`; expected: all pass, 3 PNGs. Then manual test channel run (requires secrets/credentials). If gate fails: do not leave the branch; report full error.

```bash
git add tests/integration/test_pipeline.py scripts/gates.ps1 scripts/gates.sh docs/RUNBOOK.md
git commit -m "test: integration pipeline and gates"
```

---

## Self-Review Checklist

- Spec coverage: OAuth PKCE, playlists/likes, backfill/steady, coverage, 8 chips, 4:3, provider chain, local Bot API, manual drops, dedup, prod/test, Docker, backup, health — each maps to a task.
- Types: `Track`, `AudioFile`, `Job`, `Post`, `CardData`, `MatchResult`, `PostLink`, `IngestRequest` consistent across tasks.
- Edge cases: text link key, FLAC >20MB, crash after photo, removed track, test→prod dedup — tests placed in Tasks 8, 9, 3, 9/12.
- No `git add -A`; explicit paths in every commit.
- No product code before this plan is approved; execution starts after plan review.
