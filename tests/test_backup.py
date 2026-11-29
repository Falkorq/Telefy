"""SQLite backup API: dated copies, rotation and validity."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from pathlib import Path

import pytest

from spotify_bot.backup import backup_database


def make_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sample (value) VALUES ('hello')")
        connection.commit()
    finally:
        connection.close()
    return path


def test_backup_creates_dated_valid_copy(tmp_path: Path) -> None:
    source = make_db(tmp_path / "spotify.db")
    backup_dir = tmp_path / "STATE" / "backup"

    target = backup_database(source, backup_dir)

    assert target.parent == backup_dir
    assert re.fullmatch(r"spotify-\d{8}\.sqlite3", target.name)
    assert target.is_file()
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT value FROM sample").fetchone() == ("hello",)


def test_backup_keeps_only_the_newest_seven_copies(tmp_path: Path) -> None:
    source = make_db(tmp_path / "spotify.db")
    backup_dir = tmp_path / "backup"
    backup_dir.mkdir(parents=True)
    base = 1_600_000_000.0
    old: list[Path] = []
    for index in range(8):
        path = backup_dir / f"spotify-202001{index + 1:02d}.sqlite3"
        path.write_bytes(b"placeholder")
        os.utime(path, (base + index, base + index))
        old.append(path)

    target = backup_database(source, backup_dir, keep=7)

    remaining = sorted(backup_dir.glob("spotify-*.sqlite3"))
    assert len(remaining) == 7
    assert target in remaining
    assert not old[0].exists()
    assert not old[1].exists()
    assert old[-1].exists()


def test_backup_rerun_same_day_overwrites_in_place(tmp_path: Path) -> None:
    source = make_db(tmp_path / "spotify.db")
    backup_dir = tmp_path / "backup"

    first = backup_database(source, backup_dir)
    second = backup_database(source, backup_dir)

    assert first == second
    assert len(list(backup_dir.glob("spotify-*.sqlite3"))) == 1


@pytest.mark.skipif(
    os.name == "nt", reason="POSIX permission bits are not meaningful on Windows"
)
def test_backup_and_directory_are_owner_only(tmp_path: Path) -> None:
    source = make_db(tmp_path / "spotify.db")
    backup_dir = tmp_path / "STATE" / "backup"

    target = backup_database(source, backup_dir)

    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700


def test_backup_missing_source_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        backup_database(tmp_path / "missing.sqlite3", tmp_path / "backup")
