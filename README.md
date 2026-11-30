# Telefy

> **Spotify → Telegram, beautifully.**
> A personal channel that turns playlists and Liked Songs into a curated feed: one
> 1440×1080 card, one audio file, zero manual filing.

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.34-2CA5E0?logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![Bot API](https://img.shields.io/badge/Telegram_Bot_API-rich_messages-26A5E4?logo=telegram&logoColor=white)](https://core.telegram.org/bots/api)
[![License](https://img.shields.io/badge/license-MIT-2ea44f)](LICENSE)

![Telefy card](docs/preview/card-mockup.png)

## What it does

Telefy is a self-hosted Spotify → Telegram publisher.

- **Pull, not push.** It reads Spotify playlists and Liked Songs through OAuth 2.0
  PKCE, matches each track to local/high-quality audio, and publishes on a
  backfill/steady schedule.
- **Manual drops are welcome.** Drop an audio file or a Spotify track link into
  the channel; Telefy detects it, publishes the formatted post, and removes the
  raw message only after the photo and audio are safely sent. For tag-only
  files it retries Spotify search with a normalized title (so
  `(Ft …)`/`feat.` does not hide the track) and falls back to embedded ID3/MP4/
  FLAC artwork when the album cover is only in the file.
- **It measures coverage.** ISRC → normalized tags → RapidFuzz + duration, with
  `bot coverage` and `reports/missing.csv` instead of guessing about the
  library.
- **It does not duplicate.** Per-channel dedup by Spotify ID and file unique ID,
  durable SQLite state, restart-safe job claims, and crash recovery.
- **It looks like the reference.** A white Material You surface, periwinkle
  blobs, mint panel, eight metadata chips, Inter + Material Symbols, rendered
  offline at 1440×1080 (4:3).
- **It has a real owner panel.** DM the same bot, paste a playlist link, toggle
  Liked Songs, sync, inspect coverage or pause publication from a rich-message
  dashboard with premium emoji.

## Owner control panel

Open the bot DM and send `/start` (or `/panel`). The panel is owner-only and
uses Telegram's rich messages: tables, `<tg-button>` actions and custom emoji
from the `TgAndroidIcons` set (with an ordinary-emoji fallback). Emoji IDs are
resolved at runtime; aliases cover the sticker set's missing variation
selectors (`⚙️` → `⚙`, `♥` → `❤`, `↻` → `🔄`, `📡` → `📶`). Owner success and
error DMs use the same rich style with a bold title and a human-readable
reason instead of a raw track id.

- **Paste a playlist link** (`open.spotify.com/playlist/...` or
  `spotify:playlist:...`): Telefy stores it, backfills its existing tracks, then
  keeps tracking additions. Playlist reads support both the current
  `/playlists/{id}/items` contract and the deprecated `/tracks` one; in Spotify
  Development Mode the account must own or collaborate on the playlist.
- **Liked Songs** toggle: enabling backfills current likes; new likes are
  tracked afterwards.
- **Sync now**, **Coverage**, **Settings**, **Pause/Resume**.
- Each playlist has enable/disable and remove buttons; removing never deletes
  already published posts.
- Test/prod mode is shown, not toggled from the panel; switching still requires
  `PROD_ENABLED=true` + restart, so a stray tap cannot post to prod.

Rich messages need the current Bot API and the local Bot API server from the
compose stack. If the server rejects them, the panel falls back to plain text +
inline buttons.

## Architecture

```text
                 ┌──────────────────────────────┐
 Spotify API ───▶│ poll: playlists + liked       │
                 │ tracks / track_sources / jobs │
                 └──────────────┬───────────────┘
                                │ SQLite WAL
                 ┌──────────────▼───────────────┐
 channel_post ──▶│ manual drop: file / link      │
                 │ ingest key + priority job     │
                 └──────────────┬───────────────┘
                                │
                 ┌──────────────▼───────────────┐
                 │ publish: acquire → verify     │
                 │ transcode → card → photo+audio│
                 │ delete raw only after success │
                 └──────────────────────────────┘
```

## Quick start

### 1. Prerequisites

- Python 3.12 (local development) or Docker + Docker Compose (VPS)
- A Telegram bot and a channel where the bot is an admin with **post** and
  **delete** rights
- A Spotify app (`Client ID` + `Client Secret`) with the redirect URI from
  `.env`
- `api_id` / `api_hash` from [my.telegram.org](https://my.telegram.org) for the
  local Bot API server (FLAC and >20 MB uploads)

### 2. Configure

```bash
cp .env.example .env
$EDITOR .env
```

Fill at least `TG_BOT_TOKEN`, `TG_CHANNEL_ID`, `TG_TEST_CHANNEL_ID`,
`TG_OWNER_ID`, `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`,
`TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, and `PLAYLIST_IDS`.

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

`coverage` prints the percentage, match-step breakdown, top missing tracks and
match-report metrics (reason counts, 403/429, search/download latency); `--csv`
writes `STATE/reports/missing.csv`. The structured `match_reports` table keeps
the query, attempted sources and top-3 candidates for every attempt.

### 5. Run

```bash
docker compose up -d
docker compose logs -f bot
curl -fsS http://127.0.0.1:8080/healthz
```

The bot uses **long polling**, a persistent SQLite queue, APScheduler, and a
small health endpoint. The default compose stack also runs the local Bot API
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

Run from an activated `.venv`:

```powershell
.venv\Scripts\Activate.ps1
scripts\gates.ps1
```

## Audio pipeline

```text
local INBOX → streamrip (Tidal/Qobuz via STREAMRIP_CONFIG)
            → yt-dlp / YouTube (ytsearch5 + score) → match_reports → missing.csv
```

Local/indexed and streamrip candidates keep the strict ISRC → normalized tags →
RapidFuzz + 3 s duration cascade. YouTube is different: Telefy reads the top
`YTDLP_SEARCH_RESULTS` flat results, asks for full info only for the top
`YTDLP_FULL_INFO_TOP_N` candidates with an unknown duration, and scores title,
artist/channel, duration band, official signals (`Topic`, VEVO, artist channel,
`Provided to YouTube by`) and version penalties (`cover`, `live`, `remix`,
karaoke, sped up, nightcore, 8D, reaction). The best candidate above the gate
is downloaded with native `bestaudio`; tags are not required for acceptance.
ffprobe records the actual codec, bitrate, duration and sample rate.

A borderline candidate (score ≥ 65, title match ≥ 70, duration within 20 s) is
not published on its own: the owner receives one DM with the video, channel,
duration and score plus «Опубликовать/Пропустить» buttons. Approval force-downloads
that exact URL but still probes the file; rejection cancels the job.

The opt-in `YTDLP_DURATION_TOLERANCE_S` (default 5, max 8) applies only to
yt-dlp. It is a maximum, not a replacement for the title/artist gate.
Local/streamrip/index remain at 3 s. The image installs `yt-dlp[default]`
(EJS challenge scripts) alongside Deno; without it some YouTube formats fail
with a bot check even when cookies are present.

`bot doctor` warns when the cookie file is missing `LOGIN_INFO`/`SAPISID`
(a partial, logged-out export). For datacenter IPs use a residential
`YTDLP_PROXY`; after a confirmed bot check Telefy pauses yt-dlp for
`YTDLP_BOT_CHECK_COOLDOWN_MIN` instead of hammering every queued track.
Search/full-info/download calls also use the cookie file and proxy.

Every attempt is stored in the `match_reports` table and surfaced by
`bot coverage` / `--json` / `--csv` with reason codes (`no_candidates`,
`below_threshold`, `duration_mismatch`, `download_failed`, `bot_check`,
`geo_blocked`, `age_restricted`), query, attempted sources and top-3 candidates.
Search results and fresh negative outcomes are cached (`search_cache` and
`match_reports`) so daily retries do not hammer YouTube.

Output is MP3/M4A AAC 320; everything else is transcoded. `sendAudio` receives
Spotify `performer`/`title`/`duration` and a 320×320 thumbnail.

## Card

- 1440×1080 (4:3), PNG, 2× supersampling
- `#F9F9FF` canvas, white surface, periwinkle blobs, mint wave
- 8 chips: year, duration, explicit, quality + album type, track number, total
  tracks, disc
- Inter for Latin/Cyrillic and Noto Sans JP for Japanese/Chinese/Korean text,
  plus Material Symbols Rounded; all bundled with licenses, no internet needed
  at render time
- `bot render --dry-run` verifies three fixture cards at exactly 1440×1080

## Data & safety

- SQLite WAL, foreign keys, atomic `BEGIN IMMEDIATE` job claims
- The bot container gets supplementary gid `101` from Compose so it can read
  the `0640` files written by the local Bot API (manual drops)
- `posts` is unique per `(channel_id, post_key)`; test and prod are separate
  archives
- `STATE/backup/` keeps 7 daily SQLite backups
- Secrets live only in `.env` / mounted secret files; the DB, WAL, SHM, and
  backups are chmod 0600 on Linux
- Raw manual posts are deleted only after photo + audio succeed
- `PROD_ENABLED=false` by default: the bot listens to the test channel until
  you explicitly switch

## Tests

```text
ruff check .        clean
mypy .              clean (54 source files)
pytest -q           606 passed, 4 skipped
render --dry-run    3 PNG verified at 1440×1080
```

The suite includes unit tests, a mocked end-to-end pipeline with real SQLite
and the real card renderer, and gate scripts that reject stale/incorrect
preview PNGs.

## Docs

- [Design](docs/superpowers/specs/2026-11-29-spotify-bot-design.md)
- [Control bot design](docs/superpowers/specs/2026-11-29-telefy-control-bot-design.md)
- [Decisions](docs/DECISIONS.md)
- [Plan](docs/superpowers/plans/2026-11-29-spotify-bot.md)
- [Roadmap](docs/ROADMAP.md)
- [Runbook](docs/RUNBOOK.md)
- [Final report](docs/REPORT.md)

## Status

v3 + the owner control panel are complete and green on automated gates. Live
Telegram/Spotify/Docker gates require real credentials, a test channel, and a
VPS; they are intentionally not represented as passed. Rich-message rendering
and `TgAndroidIcons` need a live Bot API session for final visual QA.

## License

MIT © 2026 Yui
