"""SQLite persistence: schema migrations, state and typed helpers."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import aiosqlite

from .models import (
    AudioFile,
    CollectionType,
    Job,
    JobKind,
    JobStatus,
    ManualIngest,
    Post,
    Track,
    TrackSource,
    utcnow_iso,
)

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

MIGRATIONS: tuple[str, ...] = (MIGRATION_1,)


class Database:
    """Async SQLite wrapper with a small typed domain API."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._conn: aiosqlite.Connection | None = None

    @property
    def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected")
        return self._conn

    async def connect(self) -> None:
        if self._conn is not None:
            return
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path)
        conn.row_factory = aiosqlite.Row
        self._conn = conn
        try:
            for pragma in (
                "PRAGMA journal_mode=WAL",
                "PRAGMA busy_timeout=5000",
                "PRAGMA foreign_keys=ON",
            ):
                async with conn.execute(pragma) as cursor:
                    await cursor.fetchone()
            await conn.commit()
        except Exception:
            await conn.close()
            self._conn = None
            raise

    async def close(self) -> None:
        if self._conn is None:
            return
        await self._conn.close()
        self._conn = None

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        conn = self.connection
        try:
            async with conn.execute(sql, self._params(params)):
                pass
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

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
              added_at=COALESCE(excluded.added_at, tracks.added_at),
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

    async def get_primary_source(self, spotify_id: str) -> TrackSource | None:
        track = await self.fetch_one(
            "SELECT primary_source_id FROM tracks WHERE spotify_id=?", (spotify_id,)
        )
        if track is not None and track["primary_source_id"] is not None:
            row = await self.fetch_one(
                "SELECT * FROM track_sources WHERE id=?",
                (track["primary_source_id"],),
            )
            if row is not None:
                return self._source_from_row(row)
        row = await self.fetch_one(
            """
            SELECT * FROM track_sources
            WHERE spotify_id=?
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
              bitrate, size, source, created_at, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
              matched_spotify_id=excluded.matched_spotify_id,
              isrc=excluded.isrc,
              title=excluded.title,
              artist=excluded.artist,
              duration_s=excluded.duration_s,
              codec=excluded.codec,
              bitrate=excluded.bitrate,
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
                file.size,
                file.source,
                file.created_at,
                file.deleted_at,
            ),
        )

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
            size=row["size"],
            source=row["source"],
            created_at=row["created_at"],
            deleted_at=row["deleted_at"],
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
