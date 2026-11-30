<div align="center">

<h1>Telefy</h1>

**Spotify → Telegram, beautifully.**

Playlists and Liked Songs become a curated channel: one 1440×1080 card,
one audio file, zero manual filing.

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.34-2CA5E0?style=flat-square&logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?style=flat-square&logo=docker&logoColor=white)](docker-compose.yml)
[![Tests](https://img.shields.io/badge/tests-606_passed-2ea44f?style=flat-square)](#tests)
[![Quality](https://img.shields.io/badge/quality-clean-2ea44f?style=flat-square)](#tests)
[![License](https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square)](LICENSE)

<img src="docs/preview/card-mockup.png" alt="Telefy post card preview" width="820" />

</div>

> [!NOTE]
> Telefy is self-hosted and built for a single owner and channel. It runs on
> Python 3.12, aiogram 3, SQLite WAL, and Docker — no external database or
> message queue required.

## Contents

- [What it does](#what-it-does)
- [Owner control panel](#owner-control-panel)
- [How matching works](#how-matching-works)
- [Architecture](#architecture)
- [Quick start](#quick-start)
- [Commands](#commands)
- [Configuration](#configuration)
- [Reliability and safety](#reliability-and-safety)
- [Card design](#card-design)
- [Tests](#tests)
- [Project layout](#project-layout)
- [Docs](#docs)
- [License](#license)

## What it does

| Capability | What it gives you |
|---|---|
| **Spotify sync** | OAuth 2.0 PKCE for playlists and Liked Songs, incremental polling, and a durable `track_sources` map. |
| **Audio matching** | A cascading matcher over `INBOX/`, streamrip (Tidal/Qobuz), and yt-dlp — ISRC first, then normalized tags, RapidFuzz, and duration. |
| **Human review** | Borderline YouTube candidates are never auto-published. The owner gets one DM with the video, channel, durations, score, and **Publish / Skip** buttons. |
| **Manual drops** | Drop an audio file or Spotify link into the channel. Telefy publishes the formatted post and removes the raw message only after both sends succeed. |
| **Owner panel** | A rich-message DM dashboard for playlists, Liked Songs, sync, coverage, settings, and pause/resume. |
| **Crash safety** | SQLite WAL, atomic job claims, per-channel deduplication, restart recovery, and 7 daily backups. |
| **Card renderer** | Fully offline 1440×1080 PNGs with Inter, Noto Sans JP, Material Symbols, periwinkle blobs, and a mint panel. |

## Owner control panel

Open the bot DM and send `/start` (or `/panel`). The panel is owner-only and
uses Telegram rich messages: tables, `<tg-button>` actions, and custom emoji
from the `TgAndroidIcons` set with an ordinary-emoji fallback.

- **Paste a playlist link** (`open.spotify.com/playlist/...` or
  `spotify:playlist:...`). Telefy stores it, backfills existing tracks, and keeps
  tracking additions. Both the current `/playlists/{id}/items` contract and the
  deprecated `/tracks` contract are supported.
- **Toggle Liked Songs.** Enabling backfills current likes; new likes are
  tracked afterwards.
- **Sync, coverage, settings, pause/resume.** Each playlist has enable/disable
  and remove actions. Removing a playlist never deletes already published posts.
- **Test/prod is visible, not switchable from the panel.** Going live still
  requires `PROD_ENABLED=true` plus a restart, so a stray tap cannot post to prod.

> [!TIP]
> Rich messages need the local Bot API server from the Compose stack. If the
> server rejects them, the panel falls back to plain text with inline buttons.

## How matching works

```text
INBOX / indexed  ─┐
streamrip        ─┼─▶ match ─▶ verify ─▶ transcode ─▶ card ─▶ Telegram
yt-dlp + score   ─┘
```

Local/indexed and streamrip candidates keep the strict cascade: ISRC →
normalized tags → RapidFuzz + 3 s duration. YouTube is different: Telefy reads
the top `YTDLP_SEARCH_RESULTS` flat results, fetches full info only for the top
`YTDLP_FULL_INFO_TOP_N` candidates with unknown duration, and scores:

- title and artist/channel similarity;
- duration band;
- official signals: `Topic`, VEVO, artist channel, `Provided to YouTube by`;
- version penalties: cover, live, remix, karaoke, sped up, nightcore, 8D,
  reaction.

The best candidate above the gate is downloaded as native `bestaudio`; tags are
not required for acceptance. `ffprobe` records the actual codec, bitrate,
duration, and sample rate.

| Outcome | When | What happens |
|---|---|---|
| **Auto publish** | Candidate passes title/artist/duration gates and score ≥ 80 | Download, probe, transcode, render, post |
| **Owner review** | No accepted candidate, but score ≥ 65, title match ≥ 70, duration within 20 s | One DM with **Publish / Skip** buttons; approval force-downloads that exact URL and still probes the file |
| **Missing** | Anything else | Reason is stored in `match_reports`, the job retries with backoff, and coverage reports surface it |

Every attempt is stored in `match_reports` with query, attempted sources,
reason code (`no_candidates`, `below_threshold`, `duration_mismatch`,
`download_failed`, `bot_check`, `geo_blocked`, `age_restricted`), and top
candidates. Search results and fresh negative outcomes are cached in
`search_cache` and `match_reports`.

### YouTube reliability

- `YTDLP_DURATION_TOLERANCE_S` is opt-in for yt-dlp only (default 5, range 3–8).
  It is a maximum, not a replacement for the title/artist gate.
- The image bundles `yt-dlp[default]` with Deno for EJS challenge scripts.
- `bot doctor` warns when the cookie file is missing `LOGIN_INFO`/`SAPISID`
  (a partial, logged-out export).
- For datacenter IPs, set a residential `YTDLP_PROXY`. After a confirmed bot
  check, Telefy pauses yt-dlp for `YTDLP_BOT_CHECK_COOLDOWN_MIN` instead of
  hammering the queue.
- Cookies, proxy, search, full-info, and download calls all go through the same
  provider path.

## Architecture

```mermaid
flowchart LR
    subgraph Input
        SP[Spotify API]
        CH[Channel drop]
    end

    subgraph Core
        POLL[Poller]
        DB[(SQLite WAL)]
        Q[Job queue]
        MATCH[Audio matcher<br/>local · streamrip · yt-dlp]
        REVIEW[Owner review]
        RENDER[Transcode + card]
    end

    subgraph Output
        TG[Telegram channel]
        DM[Owner DM]
    end

    SP --> POLL --> DB
    CH --> DB
    DB --> Q --> MATCH
    MATCH -->|accepted| RENDER
    MATCH -->|borderline| REVIEW --> DM
    REVIEW -->|approve| RENDER
    RENDER --> TG
```

The publisher is deliberately boring: one durable job queue, one claimed job at
a time per worker, and a post row inserted only after the photo and audio are
accepted by Telegram. A crash between sends is recovered from persisted
`sending` state instead of producing an orphaned audio message.

## Quick start

### 1. Prerequisites

- Python 3.12 for local development, or Docker + Docker Compose on a VPS.
- A Telegram bot and a channel where the bot is an admin with **post** and
  **delete** rights.
- A Spotify app (`Client ID` + `Client Secret`) with the redirect URI from
  `.env`.
- `api_id` / `api_hash` from [my.telegram.org](https://my.telegram.org) for the
  local Bot API server (FLAC and >20 MB uploads).

### 2. Configure

```bash
cp .env.example .env
$EDITOR .env
```

At minimum, fill the Telegram and Spotify credentials, owner ID, and the local
Bot API credentials:

| Variable | Purpose |
|---|---|
| `TG_BOT_TOKEN` | Bot token from `@BotFather` |
| `TG_CHANNEL_ID`, `TG_TEST_CHANNEL_ID` | Production and test channel IDs |
| `TG_OWNER_ID` | Telegram user ID allowed to use the DM panel |
| `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` | Spotify app credentials |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | Local Bot API server credentials |
| `PLAYLIST_IDS` | Optional seed playlists; more can be added from the panel |

Keep `PROD_ENABLED=false` until the test channel looks right.

### 3. Authorize Spotify once

```bash
docker compose run --rm bot auth
```

The refresh token is stored in SQLite (`auth` table); `.env` is only a
bootstrap.

### 4. Check the library

```bash
docker compose run --rm bot coverage --fetch
docker compose run --rm bot backfill --dry-run --limit 3
```

`coverage` prints the percentage, match-step breakdown, top missing tracks, and
match-report metrics (reason counts, 403/429, search/download latency). `--csv`
writes `STATE/reports/missing.csv`.

### 5. Run

```bash
docker compose up -d
docker compose logs -f bot
curl -fsS http://127.0.0.1:8080/healthz
```

The bot uses **long polling**, a persistent SQLite queue, APScheduler, and a
small health endpoint. The default Compose stack also runs the local Bot API
server (`aiogram/telegram-bot-api`) with a shared read-only volume.

## Commands

| Command | What it does |
|---|---|
| `bot auth` | One-time Spotify OAuth PKCE; stores tokens in SQLite |
| `bot poll` | Fetch playlists + Liked Songs once |
| `bot scan` | Index `INBOX/` audio into `files` |
| `bot coverage [--fetch] [--fetch-limit N] [--csv] [--json] [--on-disk]` | Coverage report + `missing.csv` |
| `bot backfill --dry-run [--limit N]` | Render the next cards without sending |
| `bot render --dry-run [<file\|url>] [--out DIR]` | Render 1 or 3 PNGs, no Telegram |
| `bot publish --once [--dry-run] [--spotify ID\|URL]` | Publish one card + audio |
| `bot doctor` | Check env, dirs, fonts, ffmpeg, yt-dlp, DB, channel admin, disk |
| `bot backup` | SQLite online backup |
| `bot run` | Long polling + scheduler + health |
| `/start`, `/panel` in DM | Owner rich dashboard (playlists, likes, sync, pause) |

Local development:

```powershell
.venv\Scripts\Activate.ps1
scripts\gates.ps1
```

## Configuration

<details>
<summary><b>Environment variables</b></summary>

| Group | Variable | Default | Purpose |
|---|---|---|---|
| Telegram | `TG_BOT_TOKEN` | — | Bot token |
| Telegram | `TG_CHANNEL_ID` | — | Production channel |
| Telegram | `TG_TEST_CHANNEL_ID` | — | Test channel |
| Telegram | `TG_OWNER_ID` | — | Owner user ID for the DM panel |
| Telegram | `USE_LOCAL_BOT_API` | `true` | Use the local Bot API server |
| Telegram | `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | — | Local Bot API credentials |
| Spotify | `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` | — | Spotify app credentials |
| Spotify | `SPOTIFY_REDIRECT_URI` | `http://127.0.0.1:8888/callback` | OAuth redirect URI |
| Spotify | `PLAYLIST_IDS` | empty | Optional seed playlists |
| Scheduling | `BACKFILL_INTERVAL_MIN` | `10` | Backfill cadence |
| Scheduling | `BACKFILL_BATCH_SIZE` | `1` | Tracks per backfill round |
| Scheduling | `BACKFILL_ORDER` | `oldest` | `oldest`, `newest`, or `playlist` |
| Scheduling | `STEADY_INTERVAL_H` | `3` | Steady-post cadence |
| Scheduling | `SPOTIFY_POLL_INTERVAL_MIN` | `15` | Spotify poll cadence |
| Audio | `AUDIO_PROVIDER_ORDER` | `local,streamrip,ytdlp` | Provider cascade |
| Audio | `STREAMRIP_CONFIG` | empty | streamrip config; skipped when empty |
| Audio | `MAX_UPLOAD_MB` | `2000` | Upload ceiling |
| Audio | `KEEP_AUDIO` | `true` | Keep matched files in the library |
| Audio | `COVERAGE_TARGET` | `85` | Coverage target, percent |
| YouTube | `YTDLP_COOKIES_FILE` | empty | Authenticated cookies file |
| YouTube | `YTDLP_PROXY` | empty | Optional HTTP/SOCKS proxy |
| YouTube | `YTDLP_SEARCH_RESULTS` | `5` | Flat results per query |
| YouTube | `YTDLP_FULL_INFO_TOP_N` | `3` | Full-info lookups for unknown durations |
| YouTube | `YTDLP_MIN_SCORE` | `80` | Auto-publish gate |
| YouTube | `YTDLP_DURATION_TOLERANCE_S` | `5` | yt-dlp tolerance, 3–8 s |
| YouTube | `YTDLP_BOT_CHECK_COOLDOWN_MIN` | `60` | Pause after a confirmed bot check |
| YouTube | `YTDLP_SEARCH_CACHE_TTL_H` | `24` | Search cache TTL |
| YouTube | `YTDLP_NEGATIVE_CACHE_TTL_H` | `6` | Negative-result cache TTL |
| Runtime | `PROD_ENABLED` | `false` | Test channel until explicitly enabled |
| Runtime | `TZ` | `Europe/Moscow` | Scheduler timezone |
| Runtime | `LOG_LEVEL` | `INFO` | Logging level |
| Runtime | `ODESLI_ENABLED` | `true` | Platform-link lookup in captions |

</details>

## Reliability and safety

| Guarantee | Implementation |
|---|---|
| **No duplicate posts** | `posts` is unique per `(channel_id, post_key)`; publisher checks existing posts before downloading. |
| **Restart-safe jobs** | `BEGIN IMMEDIATE` claims, stale `processing` recovery, and idempotent completion. |
| **Safe manual drops** | The raw channel message is deleted only after photo + audio succeed. |
| **Recoverable sends** | `sending` state is persisted as each Telegram step succeeds; startup recovery finalizes instead of resending. |
| **Backups** | `STATE/backup/` keeps 7 daily SQLite backups. |
| **Secrets and permissions** | `.env` is not baked into the image; DB, WAL, SHM, and backups are chmod 0600 on Linux. |
| **Production guard** | `PROD_ENABLED=false` by default; switching requires an explicit env change and restart. |

The bot container receives supplementary gid `101` from Compose so it can read
the `0640` files written by the local Bot API for manual drops.

## Card design

- 1440×1080 (4:3), PNG, 2× supersampling.
- `#F9F9FF` canvas, white surface, periwinkle blobs, mint wave.
- Eight chips: year, duration, explicit, quality + album type, track number,
  total tracks, disc.
- Inter for Latin/Cyrillic, Noto Sans JP for Japanese/Chinese/Korean, and
  Material Symbols Rounded — all bundled with licenses, no internet needed at
  render time.
- `bot render --dry-run` verifies three fixture cards at exactly 1440×1080.

## Tests

| Gate | Result |
|---|---|
| `ruff check .` | clean |
| `mypy .` | clean (54 source files) |
| `pytest -q` | **606 passed, 4 skipped** |
| `bot render --dry-run` | 3 PNGs verified at 1440×1080 |

The suite includes unit tests, a mocked end-to-end pipeline with real SQLite and
the real card renderer, plus gate scripts that reject stale or incorrect preview
PNGs.

```powershell
.venv\Scripts\Activate.ps1
scripts\gates.ps1
```

## Project layout

```text
src/spotify_bot/
├── audio/        providers, YouTube scoring, ffprobe, transcode
├── card/         layout, palette, icons, cover, renderer
├── control/      owner panel backend
├── spotify/      OAuth, client, poller, matcher, normalization
├── telegram/     bot, sender, manual ingest, control UI, health
├── db.py         schema, migrations, queue, reports
├── publish.py    acquire → verify → transcode → card → send
└── scheduler.py  backfill, steady posts, cleanup, recovery

tests/            unit + mocked end-to-end suite
docs/             design notes, runbook, roadmap, reports
scripts/          gate scripts and benchmarks
```

## Docs

| Document | What is inside |
|---|---|
| [Design](docs/superpowers/specs/2026-11-29-spotify-bot-design.md) | Original architecture and matching design |
| [Control bot design](docs/superpowers/specs/2026-11-29-telefy-control-bot-design.md) | Owner panel and rich-message design |
| [Decisions](docs/DECISIONS.md) | Trade-offs and implementation decisions |
| [Runbook](docs/RUNBOOK.md) | Deployment, operations, backups, troubleshooting |
| [Roadmap](docs/ROADMAP.md) | Planned work |
| [Final report](docs/REPORT.md) | Delivery notes and verification summary |

## License

<div align="center">

MIT © 2026 Yui

</div>
