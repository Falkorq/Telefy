"""SQLite online backup with dated filenames and simple rotation."""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

BACKUP_PREFIX = "spotify-"
BACKUP_SUFFIX = ".sqlite3"
DEFAULT_KEEP = 7
BACKUP_FILE_MODE = 0o600
BACKUP_DIR_MODE = 0o700


def _chmod_best_effort(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def backup_database(
    db_path: Path, backup_dir: Path, keep: int = DEFAULT_KEEP
) -> Path:
    """Copy ``db_path`` through the SQLite backup API and prune old copies.

    The destination is ``backup_dir/spotify-YYYYMMDD.sqlite3``. A second run
    on the same day overwrites that file. ``keep`` is the total number of
    ``spotify-*.sqlite3`` files kept (newest by modification time).
    """
    db_path = Path(db_path)
    backup_dir = Path(backup_dir)
    if not db_path.is_file():
        raise FileNotFoundError(f"database to back up does not exist: {db_path}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    _chmod_best_effort(backup_dir, BACKUP_DIR_MODE)
    target = backup_dir / f"{BACKUP_PREFIX}{datetime.now():%Y%m%d}{BACKUP_SUFFIX}"

    previous_umask = os.umask(0o077)
    try:
        source = sqlite3.connect(str(db_path))
        try:
            destination = sqlite3.connect(str(target))
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()
    finally:
        os.umask(previous_umask)
    _chmod_best_effort(target, BACKUP_FILE_MODE)

    _prune(backup_dir, keep)
    return target


def _prune(backup_dir: Path, keep: int) -> None:
    """Delete the oldest backups beyond ``keep``; never raise on cleanup."""
    if keep < 1:
        return
    candidates: list[tuple[float, Path]] = []
    for path in backup_dir.glob(f"{BACKUP_PREFIX}*{BACKUP_SUFFIX}"):
        try:
            if path.is_file():
                candidates.append((path.stat().st_mtime, path))
        except OSError:
            logger.warning("cannot stat backup candidate %s", path, exc_info=True)
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, path in candidates[keep:]:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("cannot remove old backup %s", path, exc_info=True)
