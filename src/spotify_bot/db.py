"""SQLite persistence: schema migrations, state and typed helpers."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import AsyncIterator, Sequence
from collections.abc import Collection as AbcCollection
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import aiosqlite

from .models import (
    AudioFile,
    CandidateReport,
    CollectionType,
    Job,
    JobKind,
    JobStatus,
    ManualIngest,
    MatchReason,
    MatchReport,
    MatchReview,
    Post,
    Track,
    TrackSource,
    utcnow_iso,
)
from .models import Collection as CollectionModel

MIGRATION_1 = """
CREATE TABLE IF NOT EXISTS schema_version (
  version INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracks (
  spotify_id TEXT PRIMARY KEY,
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
);

CREATE TABLE IF NOT EXISTS track_sources (
  id INTEGER PRIMARY KEY,
  spotify_id TEXT NOT NULL REFERENCES tracks(spotify_id) ON DELETE CASCADE,
  collection_type TEXT NOT NULL,
  collection_id TEXT,
  collection_name TEXT NOT NULL,
  position INTEGER,
  added_at TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(spotify_id, collection_type, collection_id)
);

CREATE TABLE IF NOT EXISTS files (
  path TEXT PRIMARY KEY,
  matched_spotify_id TEXT REFERENCES tracks(spotify_id),
  isrc TEXT,
  title TEXT,
  artist TEXT,
  duration_s REAL,
  codec TEXT,
  bitrate INTEGER,
  size INTEGER,
  source TEXT,
  created_at TEXT NOT NULL,
  deleted_at TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY,
  channel_id INTEGER NOT NULL,
  spotify_id TEXT REFERENCES tracks(spotify_id),
  file_path TEXT,
  file_unique_id TEXT,
  kind TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  order_key INTEGER NOT NULL DEFAULT 0,
  raw_chat_id INTEGER,
  raw_message_id INTEGER,
  available_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(channel_id, spotify_id),
  UNIQUE(channel_id, file_unique_id)
);

CREATE TABLE IF NOT EXISTS posts (
  channel_id INTEGER NOT NULL,
  post_key TEXT NOT NULL,
  spotify_id TEXT,
  file_unique_id TEXT,
  card_path TEXT,
  photo_message_id INTEGER,
  audio_message_id INTEGER,
  posted_at TEXT NOT NULL,
  PRIMARY KEY(channel_id, post_key)
);

CREATE TABLE IF NOT EXISTS manual_ingest (
  ingest_key TEXT PRIMARY KEY,
  channel_id INTEGER NOT NULL,
  message_id INTEGER NOT NULL,
  update_id INTEGER,
  file_unique_id TEXT,
  spotify_id TEXT,
  raw_chat_id INTEGER,
  raw_message_id INTEGER,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(channel_id, message_id)
);

CREATE TABLE IF NOT EXISTS auth (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runtime_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_track_sources_spotify ON track_sources(spotify_id);

CREATE INDEX IF NOT EXISTS idx_track_sources_active ON track_sources(active);

CREATE INDEX IF NOT EXISTS idx_files_matched ON files(matched_spotify_id);

CREATE INDEX IF NOT EXISTS idx_jobs_queue
  ON jobs(channel_id, status, priority, order_key, available_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_channel_spotify
  ON posts(channel_id, spotify_id) WHERE spotify_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_channel_file_unique
  ON posts(channel_id, file_unique_id) WHERE file_unique_id IS NOT NULL;
"""

MIGRATION_2 = """
CREATE TABLE IF NOT EXISTS collections (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  name TEXT NOT NULL,
  owner_name TEXT,
  image_url TEXT,
  track_count INTEGER,
  enabled INTEGER NOT NULL DEFAULT 1,
  backfill_pending INTEGER NOT NULL DEFAULT 0,
  added_at TEXT NOT NULL,
  last_polled_at TEXT,
  last_error TEXT
);

CREATE INDEX IF NOT EXISTS idx_collections_enabled ON collections(enabled);
"""

MIGRATION_3 = """
ALTER TABLE collections ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
"""

MATCH_STORAGE_SQL = """
CREATE TABLE IF NOT EXISTS match_reports (
  spotify_id TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  reason_code TEXT NOT NULL,
  query TEXT,
  attempted_sources TEXT NOT NULL DEFAULT '[]',
  candidates TEXT NOT NULL DEFAULT '[]',
  source TEXT,
  duration_diff_s REAL,
  actual_codec TEXT,
  actual_bitrate INTEGER,
  actual_duration_s REAL,
  actual_sample_rate INTEGER,
  search_ms INTEGER,
  download_ms INTEGER,
  probe_ms INTEGER,
  http_status INTEGER,
  fingerprint TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_match_reports_status
  ON match_reports(status, updated_at);

CREATE TABLE IF NOT EXISTS search_cache (
  cache_key TEXT PRIMARY KEY,
  payload TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_search_cache_expiry ON search_cache(expires_at);
"""

MIGRATION_4 = "ALTER TABLE files ADD COLUMN sample_rate INTEGER;\n" + MATCH_STORAGE_SQL

# Repair migration for databases that recorded version 4 before the storage
# statements were present (observed on a live deployment). It is idempotent:
# CREATE ... IF NOT EXISTS never touches existing rows.
MIGRATION_5 = MATCH_STORAGE_SQL

MIGRATION_6 = """
CREATE TABLE IF NOT EXISTS match_reviews (
  id INTEGER PRIMARY KEY,
  spotify_id TEXT NOT NULL UNIQUE,
  video_id TEXT NOT NULL,
  url TEXT NOT NULL,
  title TEXT NOT NULL,
  channel TEXT,
  duration_s REAL,
  score REAL,
  reason_code TEXT,
  status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  notified_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_match_reviews_status
  ON match_reviews(status, updated_at);
"""

MIGRATIONS: tuple[str, ...] = (
    MIGRATION_1,
    MIGRATION_2,
    MIGRATION_3,
    MIGRATION_4,
    MIGRATION_5,
    MIGRATION_6,
)

COLLECTIONS_BOOTSTRAP_KEY = "collections_bootstrapped"
LIKED_COLLECTION_ID = "liked"
LIKED_COLLECTION_NAME = "Избранное"
PLAYLIST_PLACEHOLDER_NAME = "Плейлист"

DB_FILE_MODE = 0o600
STATE_DIR_MODE = 0o700

# Identity of one Spotify collection entry: (spotify_id, collection_type, collection_id).
SourceKey = tuple[str, str, str | None]


def _chmod_best_effort(path: Path, mode: int) -> None:
    """Apply POSIX permissions; Windows and some mounts ignore them."""
    if str(path) == ":memory:":
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


class Database:
    """Async SQLite wrapper with a small typed domain API."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._tx_owner: asyncio.Task[Any] | None = None
        # Shared by every SpotifyPoller built on this DB so an owner
        # "sync now" cannot overlap with the scheduler's poll tick.
        self.poll_lock = asyncio.Lock()

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def connect(self) -> None:
        if self._conn is not None:
            return
        is_file = str(self.path) != ":memory:"
        if is_file:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _chmod_best_effort(self.path.parent, STATE_DIR_MODE)
        previous_umask = os.umask(0o077)
        conn: aiosqlite.Connection | None = None
        try:
            conn = await aiosqlite.connect(self.path)
            conn.row_factory = aiosqlite.Row
            self._conn = conn
            for pragma in (
                "PRAGMA journal_mode=WAL",
                "PRAGMA busy_timeout=5000",
                "PRAGMA foreign_keys=ON",
            ):
                async with conn.execute(pragma) as cursor:
                    await cursor.fetchone()
            await conn.commit()
        except Exception:
            if conn is not None:
                await conn.close()
            self._conn = None
            raise
        finally:
            os.umask(previous_umask)
        self.restrict_permissions()

    def restrict_permissions(self) -> None:
        """Make the DB, WAL and SHM owner-only, and ``STATE/`` 0700.

        SQLite creates ``-wal``/``-shm`` lazily, so this is also called by
        ``bot auth`` after the token write.
        """
        if str(self.path) == ":memory:":
            return
        _chmod_best_effort(self.path.parent, STATE_DIR_MODE)
        for candidate in (
            self.path,
            Path(f"{self.path}-wal"),
            Path(f"{self.path}-shm"),
        ):
            if candidate.exists():
                _chmod_best_effort(candidate, DB_FILE_MODE)

    async def close(self) -> None:
        if self._conn is None:
            return
        await self._conn.close()
        self._conn = None

    def _inside_transaction(self) -> bool:
        task = asyncio.current_task()
        return task is not None and self._tx_owner is task

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        conn = self.connection
        if self._inside_transaction():
            async with conn.execute(sql, self._params(params)):
                pass
            return
        async with self._write_lock:
            try:
                async with conn.execute(sql, self._params(params)):
                    pass
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        """Run a group of statements under ``BEGIN IMMEDIATE``.

        ``execute`` joins an open transaction instead of committing each
        statement, so callers can combine writes atomically. Writes and
        transactions are serialized in-process on the shared connection; the
        transaction-owning task may call ``execute`` re-entrantly.
        """
        if self._inside_transaction():
            yield
            return
        conn = self.connection
        async with self._write_lock:
            if conn.in_transaction:
                raise RuntimeError("a database transaction is already active")
            self._tx_owner = asyncio.current_task()
            try:
                await conn.execute("BEGIN IMMEDIATE")
                try:
                    yield
                except BaseException:
                    await conn.rollback()
                    raise
                else:
                    await conn.commit()
            finally:
                self._tx_owner = None

    async def fetch_all(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[dict[str, Any]]:
        async with self.connection.execute(sql, self._params(params)) as cursor:
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def fetch_one(
        self, sql: str, params: Sequence[Any] = ()
    ) -> dict[str, Any] | None:
        async with self.connection.execute(sql, self._params(params)) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def scalar(self, sql: str, params: Sequence[Any] = ()) -> Any:
        async with self.connection.execute(sql, self._params(params)) as cursor:
            row = await cursor.fetchone()
        return row[0] if row is not None else None

    @staticmethod
    def _params(params: Sequence[Any]) -> tuple[Any, ...]:
        """Make ``Path`` values bindable by SQLite."""
        return tuple(str(value) if isinstance(value, Path) else value for value in params)

    async def _execute_returning(
        self, sql: str, params: Sequence[Any]
    ) -> dict[str, Any] | None:
        """Run one ``RETURNING`` statement inside or outside a transaction."""
        conn = self.connection
        if self._inside_transaction():
            async with conn.execute(sql, self._params(params)) as cursor:
                row = await cursor.fetchone()
            return dict(row) if row is not None else None
        async with self._write_lock:
            try:
                async with conn.execute(sql, self._params(params)) as cursor:
                    row = await cursor.fetchone()
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        return dict(row) if row is not None else None

    async def migrate(self) -> None:
        conn = self.connection
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version ("
            "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        await conn.commit()
        current = int(await self.scalar("SELECT COALESCE(MAX(version), 0) FROM schema_version") or 0)
        for version, script in enumerate(MIGRATIONS, start=1):
            if version <= current:
                continue
            await conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in script.split(";"):
                    if statement.strip():
                        async with conn.execute(statement):
                            pass
                await conn.execute(
                    "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                    (version, utcnow_iso()),
                )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise
        await self._ensure_file_columns(conn)
        await self._ensure_match_storage(conn)
        # WAL/SHM are created lazily by the first write (usually this
        # migration), so re-apply the owner-only modes after committing.
        self.restrict_permissions()

    async def _ensure_match_storage(self, conn: aiosqlite.Connection) -> None:
        """Recreate idempotent report/cache tables on a version-skewed DB."""
        for statement in MATCH_STORAGE_SQL.split(";"):
            if statement.strip():
                await conn.execute(statement)
        await conn.commit()

    async def _ensure_file_columns(self, conn: aiosqlite.Connection) -> None:
        """Repair additive columns on databases whose version row got ahead.

        SQLite has no ``ADD COLUMN IF NOT EXISTS``; checking ``pragma
        table_info`` is the only portable idempotent form.
        """
        async with conn.execute("PRAGMA table_info(files)") as cursor:
            rows = await cursor.fetchall()
        names = {str(row[1]) for row in rows}
        if "sample_rate" not in names:
            await conn.execute("ALTER TABLE files ADD COLUMN sample_rate INTEGER")
            await conn.commit()

    async def set_state(self, key: str, value: Any) -> None:
        await self.execute(
            "INSERT INTO runtime_state (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, str(value), utcnow_iso()),
        )

    async def get_state(self, key: str, default: Any = None) -> Any:
        row = await self.fetch_one("SELECT value FROM runtime_state WHERE key=?", (key,))
        return row["value"] if row is not None else default

    async def get_auth(self, key: str) -> str | None:
        """Return a secret value from the ``auth`` table, if present."""
        row = await self.fetch_one("SELECT value FROM auth WHERE key=?", (key,))
        return row["value"] if row is not None else None

    async def set_auth(self, key: str, value: str) -> None:
        """Insert or update a secret value in the ``auth`` table."""
        await self.execute(
            "INSERT INTO auth (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, value, utcnow_iso()),
        )

    async def list_collections(
        self, enabled_only: bool = False
    ) -> list[CollectionModel]:
        """Return collections with liked first, then playlists by add time."""
        sql = "SELECT * FROM collections"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += (
            " ORDER BY CASE kind WHEN 'liked' THEN 0 ELSE 1 END, "
            "added_at, id"
        )
        rows = await self.fetch_all(sql)
        return [self._collection_from_row(row) for row in rows]

    async def get_collection(self, collection_id: str) -> CollectionModel | None:
        row = await self.fetch_one(
            "SELECT * FROM collections WHERE id=?", (collection_id,)
        )
        return self._collection_from_row(row) if row is not None else None

    async def upsert_collection(self, collection: CollectionModel) -> None:
        """Insert a collection or refresh its metadata.

        The original ``added_at`` and a previously recorded ``last_polled_at``
        survive updates; ``enabled`` and ``backfill_pending`` follow the
        supplied model.
        """
        await self.execute(
            """
            INSERT INTO collections (
              id, kind, name, owner_name, image_url, track_count, enabled,
              backfill_pending, added_at, last_polled_at, last_error, revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(id) DO UPDATE SET
              kind=excluded.kind,
              name=CASE WHEN excluded.name <> '' THEN excluded.name
                        ELSE collections.name END,
              owner_name=COALESCE(excluded.owner_name, collections.owner_name),
              image_url=COALESCE(excluded.image_url, collections.image_url),
              track_count=COALESCE(excluded.track_count, collections.track_count),
              enabled=excluded.enabled,
              backfill_pending=excluded.backfill_pending,
              last_polled_at=COALESCE(
                excluded.last_polled_at, collections.last_polled_at
              ),
              last_error=excluded.last_error,
              revision=collections.revision + 1
            """,
            (
                collection.id,
                collection.kind,
                collection.name,
                collection.owner_name,
                collection.image_url,
                collection.track_count,
                int(collection.enabled),
                int(collection.backfill_pending),
                collection.added_at,
                collection.last_polled_at,
                collection.last_error,
            ),
        )

    async def set_collection_enabled(
        self,
        collection_id: str,
        enabled: bool,
        *,
        backfill_pending: bool | None = None,
    ) -> CollectionModel | None:
        """Toggle a collection; enabling also clears the previous error."""
        pending = None if backfill_pending is None else int(backfill_pending)
        await self.execute(
            """
            UPDATE collections SET
              enabled=?,
              backfill_pending=CASE WHEN ? IS NULL THEN backfill_pending
                                    ELSE ? END,
              last_error=CASE WHEN ?=1 THEN NULL ELSE last_error END,
              revision=revision + 1
            WHERE id=?
            """,
            (int(enabled), pending, pending, int(enabled), collection_id),
        )
        return await self.get_collection(collection_id)

    async def set_collection_backfill(
        self, collection_id: str, pending: bool
    ) -> None:
        await self.execute(
            "UPDATE collections SET backfill_pending=?, revision=revision+1 "
            "WHERE id=?",
            (int(pending), collection_id),
        )

    async def mark_collection_polled(
        self,
        collection_id: str,
        *,
        name: str | None = None,
        owner_name: str | None = None,
        image_url: str | None = None,
        track_count: int | None = None,
    ) -> None:
        """Record a successful poll and clear the pending backfill flag."""
        await self.execute(
            """
            UPDATE collections SET
              name=COALESCE(?, name),
              owner_name=COALESCE(?, owner_name),
              image_url=COALESCE(?, image_url),
              track_count=COALESCE(?, track_count),
              backfill_pending=0,
              last_polled_at=?,
              last_error=NULL,
              revision=revision + 1
            WHERE id=?
            """,
            (
                name,
                owner_name,
                image_url,
                track_count,
                utcnow_iso(),
                collection_id,
            ),
        )

    async def set_collection_error(self, collection_id: str, error: str) -> None:
        await self.execute(
            "UPDATE collections SET last_error=? WHERE id=?",
            (error[:1000], collection_id),
        )

    async def deactivate_collection_sources(self, collection_id: str) -> int:
        """Mark every Spotify source belonging to one collection inactive."""
        async with self.transaction(), self.connection.execute(
            """
            UPDATE track_sources SET active=0
            WHERE collection_id=? AND active=1
              AND collection_type IN ('liked', 'playlist')
            """,
            (collection_id,),
        ) as cursor:
            changed = cursor.rowcount
        return int(changed) if changed and changed > 0 else 0

    async def count_active_tracks(self) -> int:
        """Distinct tracks that still have at least one active source."""
        value = await self.scalar(
            "SELECT COUNT(DISTINCT spotify_id) FROM track_sources WHERE active=1"
        )
        return int(value or 0)

    async def count_collection_tracks(self, collection_id: str) -> int:
        """Active track sources belonging to one collection."""
        value = await self.scalar(
            """
            SELECT COUNT(*) FROM track_sources
            WHERE collection_id=? AND active=1
              AND collection_type IN ('liked', 'playlist')
            """,
            (collection_id,),
        )
        return int(value or 0)

    async def bootstrap_collections(
        self, playlist_ids: Sequence[str]
    ) -> bool:
        """Seed ``liked`` and configured playlists exactly once per database.

        Returns ``True`` when this call performed the bootstrap. The marker
        lives in ``runtime_state`` so removing a seeded playlist later never
        re-adds it.
        """
        async with self.transaction():
            marker = await self.scalar(
                "SELECT value FROM runtime_state WHERE key=?",
                (COLLECTIONS_BOOTSTRAP_KEY,),
            )
            if marker == "1":
                # Sources whose collection row disappeared (for example a
                # playlist removed from PLAYLIST_IDS before the first control
                # bootstrap) must never stay publishable unseen.
                await self._deactivate_orphan_sources()
                await self.cancel_inactive_jobs_all_channels()
                return False

            now = utcnow_iso()
            await self.execute(
                """
                INSERT OR IGNORE INTO collections (
                  id, kind, name, enabled, backfill_pending, added_at
                ) VALUES (?, 'liked', ?, 1, 1, ?)
                """,
                (LIKED_COLLECTION_ID, LIKED_COLLECTION_NAME, now),
            )
            for playlist_id in dict.fromkeys(
                item.strip() for item in playlist_ids if item.strip()
            ):
                if playlist_id == LIKED_COLLECTION_ID:
                    continue
                await self.execute(
                    """
                    INSERT OR IGNORE INTO collections (
                      id, kind, name, enabled, backfill_pending, added_at
                    ) VALUES (?, 'playlist', ?, 1, 1, ?)
                    """,
                    (playlist_id, PLAYLIST_PLACEHOLDER_NAME, now),
                )
            await self._deactivate_orphan_sources()
            await self.cancel_inactive_jobs_all_channels()
            await self.set_state(COLLECTIONS_BOOTSTRAP_KEY, "1")
        return True

    async def _deactivate_orphan_sources(self) -> None:
        await self.execute(
            """
            UPDATE track_sources SET active=0
            WHERE active=1
              AND collection_type IN ('liked', 'playlist')
              AND collection_id NOT IN (SELECT id FROM collections)
            """
        )

    async def upsert_track(self, track: Track) -> None:
        await self.execute(
            """
            INSERT INTO tracks (
              spotify_id, isrc, title, artist, album, year, duration_ms, explicit,
              cover_url, spotify_url, track_number, disc_number, album_type,
              total_tracks, added_at, primary_source_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(spotify_id) DO UPDATE SET
              isrc=excluded.isrc,
              title=excluded.title,
              artist=excluded.artist,
              album=excluded.album,
              year=excluded.year,
              duration_ms=excluded.duration_ms,
              explicit=excluded.explicit,
              cover_url=excluded.cover_url,
              spotify_url=excluded.spotify_url,
              track_number=excluded.track_number,
              disc_number=excluded.disc_number,
              album_type=excluded.album_type,
              total_tracks=excluded.total_tracks,
              added_at=MIN(
                COALESCE(tracks.added_at, excluded.added_at),
                COALESCE(excluded.added_at, tracks.added_at)
              ),
              primary_source_id=COALESCE(
                excluded.primary_source_id, tracks.primary_source_id
              )
            """,
            (
                track.spotify_id,
                track.isrc,
                track.title,
                track.artist,
                track.album,
                track.year,
                track.duration_ms,
                int(track.explicit),
                track.cover_url,
                track.spotify_url,
                track.track_number,
                track.disc_number,
                track.album_type,
                track.total_tracks,
                track.added_at,
                track.primary_source_id,
            ),
        )

    async def get_track(self, spotify_id: str) -> Track | None:
        """Return a persisted track without calling the Spotify API."""
        row = await self.fetch_one(
            "SELECT * FROM tracks WHERE spotify_id=?", (spotify_id,)
        )
        return self._track_from_row(row) if row is not None else None

    async def upsert_source(self, source: TrackSource) -> None:
        await self.execute(
            """
            INSERT INTO track_sources (
              spotify_id, collection_type, collection_id, collection_name,
              position, added_at, active
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(spotify_id, collection_type, collection_id) DO UPDATE SET
              collection_name=excluded.collection_name,
              position=excluded.position,
              added_at=COALESCE(excluded.added_at, track_sources.added_at),
              active=excluded.active
            """,
            (
                source.spotify_id,
                source.collection_type,
                source.collection_id,
                source.collection_name,
                source.position,
                source.added_at,
                int(source.active),
            ),
        )

    async def get_active_tracks(self, channel_id: int) -> list[Track]:
        """Tracks with at least one active source.

        ``track_sources`` is global; the channel argument is kept for callers
        that scope later per-channel decisions (posts, jobs).
        """
        rows = await self.fetch_all(
            """
            SELECT DISTINCT t.*
            FROM tracks AS t
            JOIN track_sources AS s ON s.spotify_id = t.spotify_id
            WHERE s.active = 1
            ORDER BY t.spotify_id
            """,
            (),
        )
        return [self._track_from_row(row) for row in rows]

    async def deactivate_missing_sources(
        self,
        channel_id: int,
        seen: AbcCollection[SourceKey],
        *,
        collection_ids: AbcCollection[str] | None = None,
    ) -> int:
        """Mark polled collections that disappeared from Spotify as inactive.

        Manual sources are never touched: they are not part of a Spotify
        response. ``channel_id`` is reserved for per-channel source sets.
        When ``collection_ids`` is supplied, only sources from those
        collections are considered, so a failed fetch cannot wipe a whole
        playlist.
        """
        seen_set = set(seen)
        included = set(collection_ids) if collection_ids is not None else None
        async with self.transaction():
            rows = await self.fetch_all(
                "SELECT id, spotify_id, collection_type, collection_id "
                "FROM track_sources WHERE active=1 "
                "AND collection_type IN ('liked', 'playlist')"
            )
            missing = [
                row["id"]
                for row in rows
                if (included is None or row["collection_id"] in included)
                and (
                    row["spotify_id"],
                    row["collection_type"],
                    row["collection_id"],
                )
                not in seen_set
            ]
            for source_id in missing:
                await self.execute(
                    "UPDATE track_sources SET active=0 WHERE id=?", (source_id,)
                )
        return len(missing)

    async def active_tracks_without_post(self, channel_id: int) -> list[Track]:
        """Tracks with an active source and no post in this channel."""
        rows = await self.fetch_all(
            """
            SELECT DISTINCT t.*
            FROM tracks AS t
            JOIN track_sources AS s ON s.spotify_id = t.spotify_id
            WHERE s.active = 1
              AND NOT EXISTS (
                SELECT 1 FROM posts AS p
                WHERE p.channel_id = ? AND p.spotify_id = t.spotify_id
              )
            ORDER BY t.spotify_id
            """,
            (channel_id,),
        )
        return [self._track_from_row(row) for row in rows]

    async def enqueue_job(
        self,
        *,
        channel_id: int,
        kind: JobKind,
        spotify_id: str | None = None,
        file_path: Path | None = None,
        file_unique_id: str | None = None,
        priority: int = 0,
        order_key: int = 0,
        raw_chat_id: int | None = None,
        raw_message_id: int | None = None,
        available_at: str | None = None,
    ) -> int | None:
        """Insert a scheduled job, or requeue it if it was cancelled.

        An existing pending/processing/done/failed/missing job blocks a new
        scheduled job for the same track. Returns the job id, or ``None`` when
        an existing job was left untouched.
        """
        now = utcnow_iso()
        sql = """
            INSERT INTO jobs (
              channel_id, spotify_id, file_path, file_unique_id, kind, priority,
              status, attempts, order_key, raw_chat_id, raw_message_id,
              available_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_id, spotify_id) DO UPDATE SET
              kind=CASE
                WHEN jobs.status='cancelled' THEN excluded.kind
                WHEN jobs.status='pending' AND jobs.kind='steady'
                     AND excluded.kind='backfill' THEN 'backfill'
                ELSE jobs.kind END,
              priority=CASE
                WHEN jobs.status='cancelled'
                THEN MAX(jobs.priority, excluded.priority)
                ELSE jobs.priority END,
              status='pending',
              attempts=CASE
                WHEN jobs.status='cancelled' THEN 0
                ELSE jobs.attempts END,
              last_error=CASE
                WHEN jobs.status='cancelled' THEN NULL
                ELSE jobs.last_error END,
              order_key=CASE
                WHEN jobs.status='cancelled'
                  OR (jobs.status='pending' AND jobs.kind='steady'
                      AND excluded.kind='backfill')
                THEN excluded.order_key
                ELSE jobs.order_key END,
              available_at=CASE
                WHEN jobs.status='cancelled' THEN excluded.available_at
                ELSE jobs.available_at END,
              updated_at=excluded.updated_at
            WHERE jobs.status='cancelled'
               OR (jobs.status='pending' AND jobs.kind='steady'
                   AND excluded.kind='backfill')
            RETURNING id
        """
        params = (
            channel_id,
            spotify_id,
            file_path,
            file_unique_id,
            kind,
            priority,
            order_key,
            raw_chat_id,
            raw_message_id,
            available_at,
            now,
            now,
        )
        row = await self._execute_returning(sql, params)
        return int(row["id"]) if row is not None else None

    async def insert_job(self, job: Job) -> int:
        """Insert a job and return its id; raises ``IntegrityError`` on a conflict."""
        sql = """
            INSERT INTO jobs (
              channel_id, spotify_id, file_path, file_unique_id, kind, priority,
              status, attempts, last_error, order_key, raw_chat_id,
              raw_message_id, available_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
        """
        params = (
            job.channel_id,
            job.spotify_id,
            job.file_path,
            job.file_unique_id,
            job.kind,
            job.priority,
            job.status,
            job.attempts,
            job.last_error,
            job.order_key,
            job.raw_chat_id,
            job.raw_message_id,
            job.available_at,
            job.created_at,
            job.updated_at,
        )
        row = await self._execute_returning(sql, params)
        if row is None:
            raise RuntimeError("insert into jobs returned no id")
        return int(row["id"])

    async def find_job_for_manual(
        self,
        channel_id: int,
        spotify_id: str | None,
        file_unique_id: str | None,
    ) -> Job | None:
        """Find the job an incoming manual drop collides with."""
        row: dict[str, Any] | None = None
        if spotify_id is not None:
            row = await self.fetch_one(
                "SELECT * FROM jobs WHERE channel_id=? AND spotify_id=? LIMIT 1",
                (channel_id, spotify_id),
            )
        if row is None and file_unique_id is not None:
            row = await self.fetch_one(
                "SELECT * FROM jobs WHERE channel_id=? AND file_unique_id=? LIMIT 1",
                (channel_id, file_unique_id),
            )
        return self._job_from_row(row) if row is not None else None

    async def promote_manual_job(
        self,
        job_id: int,
        *,
        channel_id: int,
        spotify_id: str | None,
        file_path: Path | None,
        file_unique_id: str | None,
        raw_chat_id: int | None,
        raw_message_id: int | None,
        priority: int = 100,
    ) -> None:
        """Turn a colliding job into a high-priority manual job."""
        # Do not copy an identity that another job already owns: the unique
        # (channel_id, spotify_id) / (channel_id, file_unique_id) keys win.
        if spotify_id is not None and await self.scalar(
            "SELECT 1 FROM jobs WHERE channel_id=? AND spotify_id=? AND id<>?",
            (channel_id, spotify_id, job_id),
        ):
            spotify_id = None
        if file_unique_id is not None and await self.scalar(
            "SELECT 1 FROM jobs WHERE channel_id=? AND file_unique_id=? AND id<>?",
            (channel_id, file_unique_id, job_id),
        ):
            file_unique_id = None
        await self.execute(
            """
            UPDATE jobs SET
              priority=MAX(priority, ?),
              kind='manual',
              status=CASE WHEN status IN ('processing', 'done') THEN status
                          ELSE 'pending' END,
              attempts=CASE WHEN status IN ('processing', 'done') THEN attempts
                            ELSE 0 END,
              last_error=CASE WHEN status IN ('processing', 'done') THEN last_error
                              ELSE NULL END,
              available_at=CASE WHEN status IN ('processing', 'done') THEN available_at
                                ELSE NULL END,
              spotify_id=COALESCE(spotify_id, ?),
              file_path=COALESCE(?, file_path),
              file_unique_id=COALESCE(file_unique_id, ?),
              raw_chat_id=COALESCE(?, raw_chat_id),
              raw_message_id=COALESCE(?, raw_message_id),
              updated_at=?
            WHERE id=?
            """,
            (
                priority,
                spotify_id,
                file_path,
                file_unique_id,
                raw_chat_id,
                raw_message_id,
                utcnow_iso(),
                job_id,
            ),
        )

    async def claim_job(
        self, channel_id: int, kind: JobKind | None = None
    ) -> Job | None:
        """Atomically move the next pending job to ``processing``."""
        now = utcnow_iso()
        kind_clause = "AND kind = ?" if kind is not None else ""
        params: list[Any] = [now, channel_id, now]
        if kind is not None:
            params.append(kind)
        sql = f"""
            UPDATE jobs SET status='processing', updated_at=?
            WHERE id = (
              SELECT id FROM jobs
              WHERE channel_id=?
                AND status='pending'
                AND (available_at IS NULL OR available_at <= ?)
                {kind_clause}
                AND (
                  kind='manual'
                  OR spotify_id IS NULL
                  OR EXISTS (
                    SELECT 1 FROM track_sources AS s
                    WHERE s.spotify_id = jobs.spotify_id AND s.active = 1
                  )
                )
              ORDER BY priority DESC, order_key ASC, created_at ASC, id ASC
              LIMIT 1
            ) AND status='pending'
            RETURNING *
        """
        async with self.transaction(), self.connection.execute(
            sql, self._params(params)
        ) as cursor:
            row = await cursor.fetchone()
        return self._job_from_row(dict(row)) if row is not None else None

    async def cancel_inactive_jobs(self, channel_id: int) -> int:
        """Cancel pending scheduled jobs whose track has no active source."""
        async with self.transaction(), self.connection.execute(
            """
                UPDATE jobs SET status='cancelled', updated_at=?
                WHERE channel_id=?
                  AND status='pending'
                  AND kind IN ('backfill', 'steady')
                  AND spotify_id IS NOT NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM track_sources AS s
                    WHERE s.spotify_id = jobs.spotify_id AND s.active = 1
                  )
                """,
            (utcnow_iso(), channel_id),
        ) as cursor:
            changed = cursor.rowcount
        return int(changed) if changed and changed > 0 else 0

    async def cancel_inactive_jobs_all_channels(self) -> int:
        """Cancel orphaned scheduled jobs after a bootstrap source cleanup."""
        async with self.transaction(), self.connection.execute(
            """
                UPDATE jobs SET status='cancelled', updated_at=?
                WHERE status='pending'
                  AND kind IN ('backfill', 'steady')
                  AND spotify_id IS NOT NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM track_sources AS s
                    WHERE s.spotify_id = jobs.spotify_id AND s.active = 1
                  )
                """,
            (utcnow_iso(),),
        ) as cursor:
            changed = cursor.rowcount
        return int(changed) if changed and changed > 0 else 0

    async def release_job(self, job_id: int) -> None:
        """Return a claimed job to ``pending`` without recording an error."""
        await self.execute(
            "UPDATE jobs SET status='pending', updated_at=? "
            "WHERE id=? AND status='processing'",
            (utcnow_iso(), job_id),
        )

    async def complete_job(self, job_id: int, post: Post) -> None:
        """Insert the post and mark the job done in one transaction."""
        async with self.transaction():
            await self.insert_post(post)
            await self.execute(
                "UPDATE jobs SET status='done', last_error=NULL, available_at=NULL, "
                "updated_at=? WHERE id=?",
                (utcnow_iso(), job_id),
            )

    async def fail_job(
        self,
        job_id: int,
        error: str,
        status: JobStatus,
        available_at: str | None,
    ) -> None:
        """Record a failed attempt and schedule the next retry."""
        await self.execute(
            "UPDATE jobs SET status=?, last_error=?, attempts=attempts+1, "
            "available_at=?, updated_at=? WHERE id=?",
            (status, error, available_at, utcnow_iso(), job_id),
        )

    async def get_primary_source(self, spotify_id: str) -> TrackSource | None:
        track = await self.fetch_one(
            "SELECT primary_source_id FROM tracks WHERE spotify_id=?", (spotify_id,)
        )
        if track is not None and track["primary_source_id"] is not None:
            row = await self.fetch_one(
                "SELECT * FROM track_sources WHERE id=? AND active=1",
                (track["primary_source_id"],),
            )
            if row is not None:
                return self._source_from_row(row)
        row = await self.fetch_one(
            """
            SELECT * FROM track_sources
            WHERE spotify_id=? AND active=1
            ORDER BY
              CASE collection_type
                WHEN 'manual' THEN 0
                WHEN 'liked' THEN 1
                ELSE 2
              END,
              COALESCE(added_at, ''),
              id
            LIMIT 1
            """,
            (spotify_id,),
        )
        return self._source_from_row(row) if row is not None else None

    async def get_files(self) -> list[AudioFile]:
        rows = await self.fetch_all("SELECT * FROM files ORDER BY created_at, path")
        return [self._file_from_row(row) for row in rows]

    async def upsert_file(self, file: AudioFile) -> None:
        await self.execute(
            """
            INSERT INTO files (
              path, matched_spotify_id, isrc, title, artist, duration_s, codec,
              bitrate, sample_rate, size, source, created_at, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
              matched_spotify_id=excluded.matched_spotify_id,
              isrc=excluded.isrc,
              title=excluded.title,
              artist=excluded.artist,
              duration_s=excluded.duration_s,
              codec=excluded.codec,
              bitrate=excluded.bitrate,
              sample_rate=excluded.sample_rate,
              size=excluded.size,
              source=excluded.source,
              created_at=excluded.created_at,
              deleted_at=excluded.deleted_at
            """,
            (
                str(file.path),
                file.matched_spotify_id,
                file.isrc,
                file.title,
                file.artist,
                file.duration_s,
                file.codec,
                file.bitrate,
                file.sample_rate,
                file.size,
                file.source,
                file.created_at,
                file.deleted_at,
            ),
        )

    async def upsert_match_report(self, report: MatchReport) -> None:
        """Persist the latest acquisition outcome for one Spotify track."""
        await self.execute(
            """
            INSERT INTO match_reports (
              spotify_id, status, reason_code, query, attempted_sources,
              candidates, source, duration_diff_s, actual_codec, actual_bitrate,
              actual_duration_s, actual_sample_rate, search_ms, download_ms,
              probe_ms, http_status, fingerprint, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(spotify_id) DO UPDATE SET
              status=excluded.status,
              reason_code=excluded.reason_code,
              query=excluded.query,
              attempted_sources=excluded.attempted_sources,
              candidates=excluded.candidates,
              source=excluded.source,
              duration_diff_s=excluded.duration_diff_s,
              actual_codec=excluded.actual_codec,
              actual_bitrate=excluded.actual_bitrate,
              actual_duration_s=excluded.actual_duration_s,
              actual_sample_rate=excluded.actual_sample_rate,
              search_ms=excluded.search_ms,
              download_ms=excluded.download_ms,
              probe_ms=excluded.probe_ms,
              http_status=excluded.http_status,
              fingerprint=excluded.fingerprint,
              updated_at=excluded.updated_at
            """,
            (
                report.spotify_id,
                report.status,
                report.reason_code.value,
                report.query,
                json.dumps(list(report.attempted_sources), ensure_ascii=False),
                json.dumps(
                    [item.to_dict() for item in report.candidates[:3]],
                    ensure_ascii=False,
                ),
                report.source,
                report.duration_diff_s,
                report.actual_codec,
                report.actual_bitrate,
                report.actual_duration_s,
                report.actual_sample_rate,
                report.search_ms,
                report.download_ms,
                report.probe_ms,
                report.http_status,
                report.fingerprint,
                report.created_at,
                report.updated_at,
            ),
        )

    async def get_match_report(self, spotify_id: str) -> MatchReport | None:
        row = await self.fetch_one(
            "SELECT * FROM match_reports WHERE spotify_id=?", (spotify_id,)
        )
        return self._match_report_from_row(row) if row is not None else None

    async def list_match_reports(self, status: str | None = None) -> list[MatchReport]:
        sql = "SELECT * FROM match_reports"
        params: tuple[Any, ...] = ()
        if status is not None:
            sql += " WHERE status=?"
            params = (status,)
        sql += " ORDER BY updated_at DESC, spotify_id"
        return [
            self._match_report_from_row(row)
            for row in await self.fetch_all(sql, params)
        ]

    async def delete_match_report(self, spotify_id: str) -> None:
        await self.execute(
            "DELETE FROM match_reports WHERE spotify_id=?", (spotify_id,)
        )

    async def upsert_match_review(self, review: MatchReview) -> MatchReview:
        existing = await self.get_match_review(review.spotify_id)
        if existing is not None and existing.status in {"approved", "used"}:
            return existing
        await self.execute(
            """
            INSERT INTO match_reviews (
              spotify_id, video_id, url, title, channel, duration_s, score,
              reason_code, status, created_at, updated_at, notified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL)
            ON CONFLICT(spotify_id) DO UPDATE SET
              video_id=excluded.video_id,
              url=excluded.url,
              title=excluded.title,
              channel=excluded.channel,
              duration_s=excluded.duration_s,
              score=excluded.score,
              reason_code=excluded.reason_code,
              status='pending',
              notified_at=CASE
                WHEN match_reviews.video_id = excluded.video_id
                THEN match_reviews.notified_at
                ELSE NULL
              END,
              updated_at=excluded.updated_at
            """,
            (
                review.spotify_id,
                review.video_id,
                review.url,
                review.title,
                review.channel,
                review.duration_s,
                review.score,
                review.reason_code,
                review.created_at,
                review.updated_at,
            ),
        )
        stored = await self.get_match_review(review.spotify_id)
        if stored is None:  # pragma: no cover - the insert just wrote it
            raise RuntimeError("match review insert returned no row")
        return stored

    async def get_match_review(self, spotify_id: str) -> MatchReview | None:
        row = await self.fetch_one(
            "SELECT * FROM match_reviews WHERE spotify_id=?", (spotify_id,)
        )
        return self._match_review_from_row(row) if row is not None else None

    async def get_pending_review(self, spotify_id: str) -> MatchReview | None:
        row = await self.fetch_one(
            "SELECT * FROM match_reviews WHERE spotify_id=? AND status='pending'",
            (spotify_id,),
        )
        return self._match_review_from_row(row) if row is not None else None

    async def get_approved_review(self, spotify_id: str) -> MatchReview | None:
        row = await self.fetch_one(
            "SELECT * FROM match_reviews WHERE spotify_id=? AND status='approved'",
            (spotify_id,),
        )
        return self._match_review_from_row(row) if row is not None else None

    async def approve_match_review(self, review_id: int) -> MatchReview | None:
        await self.execute(
            "UPDATE match_reviews SET status='approved', updated_at=? "
            "WHERE id=? AND status='pending'",
            (utcnow_iso(), review_id),
        )
        row = await self.fetch_one(
            "SELECT * FROM match_reviews WHERE id=?", (review_id,)
        )
        return self._match_review_from_row(row) if row is not None else None

    async def reject_match_review(self, review_id: int) -> MatchReview | None:
        await self.execute(
            "UPDATE match_reviews SET status='rejected', updated_at=? "
            "WHERE id=? AND status='pending'",
            (utcnow_iso(), review_id),
        )
        row = await self.fetch_one(
            "SELECT * FROM match_reviews WHERE id=?", (review_id,)
        )
        return self._match_review_from_row(row) if row is not None else None

    async def mark_review_notified(self, review_id: int) -> None:
        now = utcnow_iso()
        await self.execute(
            "UPDATE match_reviews SET notified_at=?, updated_at=? WHERE id=?",
            (now, now, review_id),
        )

    async def mark_review_used(self, review_id: int) -> None:
        await self.execute(
            "UPDATE match_reviews SET status='used', updated_at=? WHERE id=?",
            (utcnow_iso(), review_id),
        )

    async def set_search_cache(
        self, cache_key: str, payload: str, ttl_hours: float
    ) -> None:
        now = datetime.now(UTC)
        expires_at = now + timedelta(hours=max(0.0, ttl_hours))
        await self.execute(
            "DELETE FROM search_cache WHERE expires_at <= ?",
            (now.isoformat(timespec="seconds"),),
        )
        await self.execute(
            """
            INSERT INTO search_cache (cache_key, payload, created_at, expires_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
              payload=excluded.payload,
              created_at=excluded.created_at,
              expires_at=excluded.expires_at
            """,
            (
                cache_key,
                payload,
                now.isoformat(timespec="seconds"),
                expires_at.isoformat(timespec="seconds"),
            ),
        )

    async def get_search_cache(self, cache_key: str) -> str | None:
        row = await self.fetch_one(
            "SELECT payload FROM search_cache "
            "WHERE cache_key=? AND expires_at > ?",
            (cache_key, utcnow_iso()),
        )
        return str(row["payload"]) if row is not None else None

    async def record_manual_ingest(self, ingest: ManualIngest) -> bool:
        try:
            await self.execute(
                """
                INSERT INTO manual_ingest (
                  ingest_key, channel_id, message_id, update_id, file_unique_id,
                  spotify_id, raw_chat_id, raw_message_id, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ingest.ingest_key,
                    ingest.channel_id,
                    ingest.message_id,
                    ingest.update_id,
                    ingest.file_unique_id,
                    ingest.spotify_id,
                    ingest.raw_chat_id,
                    ingest.raw_message_id,
                    ingest.status,
                    ingest.created_at,
                ),
            )
        except sqlite3.IntegrityError:
            return False
        return True

    async def get_post(
        self,
        channel_id: int,
        spotify_id: str | None = None,
        file_unique_id: str | None = None,
    ) -> Post | None:
        if spotify_id is not None and file_unique_id is not None:
            row = await self.fetch_one(
                """
                SELECT * FROM posts
                WHERE channel_id=? AND (spotify_id=? OR file_unique_id=?)
                ORDER BY posted_at DESC, post_key DESC
                LIMIT 1
                """,
                (channel_id, spotify_id, file_unique_id),
            )
        elif spotify_id is not None:
            row = await self.fetch_one(
                """
                SELECT * FROM posts
                WHERE channel_id=? AND spotify_id=?
                ORDER BY posted_at DESC, post_key DESC
                LIMIT 1
                """,
                (channel_id, spotify_id),
            )
        elif file_unique_id is not None:
            row = await self.fetch_one(
                """
                SELECT * FROM posts
                WHERE channel_id=? AND file_unique_id=?
                ORDER BY posted_at DESC, post_key DESC
                LIMIT 1
                """,
                (channel_id, file_unique_id),
            )
        else:
            row = await self.fetch_one(
                """
                SELECT * FROM posts
                WHERE channel_id=?
                ORDER BY posted_at DESC, post_key DESC
                LIMIT 1
                """,
                (channel_id,),
            )
        return self._post_from_row(row) if row is not None else None

    async def insert_post(self, post: Post) -> None:
        await self.execute(
            """
            INSERT INTO posts (
              channel_id, post_key, spotify_id, file_unique_id, card_path,
              photo_message_id, audio_message_id, posted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                post.channel_id,
                post.post_key,
                post.spotify_id,
                post.file_unique_id,
                str(post.card_path) if post.card_path is not None else None,
                post.photo_message_id,
                post.audio_message_id,
                post.posted_at,
            ),
        )

    async def count_posts(self, channel_id: int) -> int:
        value = await self.scalar(
            "SELECT COUNT(*) FROM posts WHERE channel_id=?", (channel_id,)
        )
        return int(value or 0)

    @staticmethod
    def _collection_from_row(row: dict[str, Any]) -> CollectionModel:
        return CollectionModel(
            id=row["id"],
            kind=row["kind"],
            name=row["name"],
            owner_name=row["owner_name"],
            image_url=row["image_url"],
            track_count=row["track_count"],
            enabled=bool(row["enabled"]),
            backfill_pending=bool(row["backfill_pending"]),
            added_at=row["added_at"],
            last_polled_at=row["last_polled_at"],
            last_error=row["last_error"],
            revision=int(row["revision"]),
        )

    @staticmethod
    def _track_from_row(row: dict[str, Any]) -> Track:
        return Track(
            spotify_id=row["spotify_id"],
            isrc=row["isrc"],
            title=row["title"],
            artist=row["artist"],
            album=row["album"],
            year=row["year"],
            duration_ms=row["duration_ms"],
            explicit=bool(row["explicit"]),
            cover_url=row["cover_url"],
            spotify_url=row["spotify_url"],
            track_number=row["track_number"],
            disc_number=row["disc_number"],
            album_type=row["album_type"],
            total_tracks=row["total_tracks"],
            added_at=row["added_at"],
            primary_source_id=row["primary_source_id"],
        )

    @staticmethod
    def _source_from_row(row: dict[str, Any]) -> TrackSource:
        return TrackSource(
            id=row["id"],
            spotify_id=row["spotify_id"],
            collection_type=cast(CollectionType, row["collection_type"]),
            collection_id=row["collection_id"],
            collection_name=row["collection_name"],
            position=row["position"],
            added_at=row["added_at"],
            active=bool(row["active"]),
        )

    @staticmethod
    def _file_from_row(row: dict[str, Any]) -> AudioFile:
        return AudioFile(
            path=Path(row["path"]),
            matched_spotify_id=row["matched_spotify_id"],
            isrc=row["isrc"],
            title=row["title"],
            artist=row["artist"],
            duration_s=row["duration_s"],
            codec=row["codec"],
            bitrate=row["bitrate"],
            sample_rate=row.get("sample_rate"),
            size=row["size"],
            source=row["source"],
            created_at=row["created_at"],
            deleted_at=row["deleted_at"],
        )

    @staticmethod
    def _match_review_from_row(row: dict[str, Any]) -> MatchReview:
        return MatchReview(
            id=int(row["id"]),
            spotify_id=str(row["spotify_id"]),
            video_id=str(row["video_id"]),
            url=str(row["url"]),
            title=str(row["title"]),
            channel=row["channel"],
            duration_s=row["duration_s"],
            score=row["score"],
            reason_code=row["reason_code"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            notified_at=row.get("notified_at"),
        )

    @staticmethod
    def _match_report_from_row(row: dict[str, Any]) -> MatchReport:
        try:
            reason = MatchReason(str(row["reason_code"]))
        except ValueError:
            reason = MatchReason.BELOW_THRESHOLD
        try:
            sources = tuple(json.loads(row["attempted_sources"] or "[]"))
        except (TypeError, ValueError, json.JSONDecodeError):
            sources = ()
        try:
            raw_candidates = json.loads(row["candidates"] or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            raw_candidates = []
        candidates = tuple(
            CandidateReport.from_dict(item)
            for item in raw_candidates
            if isinstance(item, dict)
        )
        return MatchReport(
            spotify_id=str(row["spotify_id"]),
            status="matched" if row["status"] == "matched" else "missing",
            reason_code=reason,
            query=row["query"],
            attempted_sources=tuple(str(item) for item in sources),
            candidates=candidates,
            source=row["source"],
            duration_diff_s=row["duration_diff_s"],
            actual_codec=row["actual_codec"],
            actual_bitrate=row["actual_bitrate"],
            actual_duration_s=row["actual_duration_s"],
            actual_sample_rate=row["actual_sample_rate"],
            search_ms=row["search_ms"],
            download_ms=row["download_ms"],
            probe_ms=row["probe_ms"],
            http_status=row["http_status"],
            fingerprint=row["fingerprint"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _job_from_row(row: dict[str, Any]) -> Job:
        return Job(
            id=row["id"],
            channel_id=row["channel_id"],
            spotify_id=row["spotify_id"],
            file_path=Path(row["file_path"]) if row["file_path"] else None,
            file_unique_id=row["file_unique_id"],
            kind=cast(JobKind, row["kind"]),
            priority=row["priority"],
            status=cast(JobStatus, row["status"]),
            attempts=row["attempts"],
            last_error=row["last_error"],
            order_key=row["order_key"],
            raw_chat_id=row["raw_chat_id"],
            raw_message_id=row["raw_message_id"],
            available_at=row["available_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _post_from_row(row: dict[str, Any]) -> Post:
        return Post(
            channel_id=row["channel_id"],
            post_key=row["post_key"],
            spotify_id=row["spotify_id"],
            file_unique_id=row["file_unique_id"],
            card_path=Path(row["card_path"]) if row["card_path"] else None,
            photo_message_id=row["photo_message_id"],
            audio_message_id=row["audio_message_id"],
            posted_at=row["posted_at"],
        )
