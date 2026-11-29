# Telefy: control bot and dynamic sources

Date: 2026-11-29  
Approved by owner: same Telefy bot, owner DM; defaults (existing+new tracks, liked backfill, steady 3 h, keep internal package `spotify_bot`).

## Goal

Add a rich-message owner panel and dynamic Spotify sources:

- Paste a Spotify playlist link into the bot DM → the playlist is stored, its current
  tracks are backfilled, and future additions are tracked automatically.
- Toggle Liked Songs; enabling backfills current likes, then tracks new ones.
- Pause/resume publication, sync now, inspect coverage — from one panel.
- Use Bot API `sendRichMessage` (aiogram 3.34 `send_rich_message`) with tables,
  rich buttons and custom emoji from `TgAndroidIcons` (fallback to ordinary emoji).

## Data

New `collections` table (migration 2):

```sql
collections(
  id TEXT PRIMARY KEY,              -- playlist id or "liked"
  kind TEXT NOT NULL,               -- liked | playlist
  name TEXT NOT NULL,
  owner_name TEXT,
  image_url TEXT,
  track_count INTEGER,
  enabled INTEGER NOT NULL DEFAULT 1,
  backfill_pending INTEGER NOT NULL DEFAULT 0,
  added_at TEXT NOT NULL,
  last_polled_at TEXT,
  last_error TEXT
)
```

`Collection` model lives in `models.py`. `PLAYLIST_IDS` seeds collections only on
first bootstrap; after that the DB is authoritative. `liked` is seeded enabled.

## Poll behaviour

`SpotifyPoller.poll` reads enabled `collections`:

- `liked` → `iter_liked`; playlists → `iter_playlist_tracks`.
- A collection's `backfill_pending=1` makes its unposted tracks `backfill`; all
  other new tracks are `steady`. The channel's first sync still makes everything
  `backfill`.
- After a successful poll, clear `backfill_pending` and update `last_polled_at`.
- Disabled collections are not fetched; their `track_sources` become inactive via
  the existing `deactivate_missing_sources`, and pending scheduled jobs are
  cancelled.
- `add`, enable, and liked-enable set `backfill_pending=1`.

## Owner panel

Same bot, DM only, owner ID check. `/start` or `/panel` opens a rich dashboard:

- Header: Telefy, mode (`тест`/`прод`), active channel, paused state.
- Table: sources, track count, state.
- Buttons: `+ Плейлист`, `♥ Избранное`, `↻ Проверить`, `Coverage`,
  `Настройки`, `Пауза/Продолжить`.
- One row of toggle/remove buttons per playlist.
- Add flow: `+ Плейлист` sends a prompt; the next DM playlist URL is validated,
  stored, and synced. Any owner DM playlist link also works.
- Pause stops `publish_tick` publication; polling continues. Prod/test is shown,
  not toggled from the panel (safety; env + restart).

Rich messages: HTML with `<h1>`, `<table>`, `<tg-button-row>`, `<tg-button>`,
`<tg-emoji>`. If `sendRichMessage` is rejected by an older Bot API/local server,
fallback to plain text + inline keyboard buttons.

## Premium emoji

At startup resolve `TgAndroidIcons` via `bot.get_sticker_set("TgAndroidIcons")`,
map `sticker.emoji → custom_emoji_id`, use `<tg-emoji emoji-id="...">` in panels.
On any error, use the ordinary emoji. IDs are runtime data, not hardcoded.

## Interfaces

`control/contracts.py` defines `ControlService`, `DashboardData`, `SyncSummary`,
`CoverageSummary`, and errors. `CollectionService` implements it. The UI receives
the protocol; the backend owns DB/poll/Spotify.

## Non-goals

- Separate control bot token/process.
- Multi-user/multi-tenant panels.
- Deleting already-published posts when a source is removed.
- Toggling prod from the panel.
- Editing rich messages in place; actions send a fresh panel and delete the old
  one when possible.
