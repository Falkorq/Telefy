"""Telegram file downloader: local Bot API files and the public fallback."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from pathlib import Path

from aiogram import Bot

from ..config import Settings

logger = logging.getLogger(__name__)

MEGABYTE = 1024 * 1024
SUFFIX_RE = re.compile(r"^\.[A-Za-z0-9]{1,10}$")
UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


class FileTooLarge(Exception):
    """The Telegram file exceeds the configured download limit."""


class FileAccessError(Exception):
    """The local Bot API file exists but the bot cannot read it."""


def _safe_stem(value: str) -> str:
    """Keep the Telegram unique id filesystem-safe without changing its shape."""
    cleaned = UNSAFE_NAME_RE.sub("_", value).strip("._-")
    return cleaned or "file"


def _suffix(value: str | None) -> str | None:
    """Return a safe lower-case extension from a file name or remote path."""
    if not value:
        return None
    suffix = Path(value).suffix.lower()
    return suffix if SUFFIX_RE.fullmatch(suffix) else None


class TelegramFileDownloader:
    """Downloads Telegram files into ``INBOX`` with a size limit.

    Local Bot API servers expose an absolute path on a shared volume, which is
    copied directly. Any other case (public API, missing volume) downloads
    through ``Bot.download_file``.
    """

    def __init__(self, bot: Bot, settings: Settings) -> None:
        self.bot = bot
        self.settings = settings

    async def download(
        self,
        file_id: str,
        file_unique_id: str,
        file_name: str | None = None,
    ) -> Path:
        """Save the file under ``INBOX/<file_unique_id><suffix>``."""
        telegram_file = await self.bot.get_file(file_id)
        remote_path: str | None = getattr(telegram_file, "file_path", None)
        suffix = _suffix(file_name) or _suffix(remote_path) or ".bin"
        destination = (
            self.settings.inbox_dir / f"{_safe_stem(file_unique_id)}{suffix}"
        )
        limit = self.settings.download_limit_mb * MEGABYTE

        local_path = Path(remote_path) if remote_path else None
        if (
            self.settings.use_local_bot_api
            and local_path is not None
            and local_path.is_file()
        ):
            try:
                self._check_size(local_path.stat().st_size, limit)
                self.settings.inbox_dir.mkdir(parents=True, exist_ok=True)
                await self._copy(local_path, destination)
            except FileTooLarge:
                raise
            except PermissionError as exc:
                destination.unlink(missing_ok=True)
                raise FileAccessError(
                    "Локальный Bot API сохранил файл, но бот не может его "
                    "прочитать. Нужна группа local Bot API (gid 101) в "
                    "docker-compose: group_add: [\"101\"]."
                ) from exc
            logger.info("copied local Bot API file to %s", destination)
            return destination

        if remote_path is None:
            raise ValueError(f"Telegram file {file_id} has no file_path")
        declared_size = getattr(telegram_file, "file_size", None)
        if declared_size is not None:
            self._check_size(int(declared_size), limit)

        self.settings.inbox_dir.mkdir(parents=True, exist_ok=True)
        try:
            await self.bot.download_file(remote_path, destination)
        except Exception:
            destination.unlink(missing_ok=True)
            raise

        size = destination.stat().st_size
        if size > limit:
            destination.unlink(missing_ok=True)
            self._check_size(size, limit)
        logger.info("downloaded Telegram file to %s", destination)
        return destination

    async def _copy(self, source: Path, destination: Path) -> None:
        try:
            await asyncio.to_thread(shutil.copyfile, source, destination)
        except Exception:
            destination.unlink(missing_ok=True)
            raise

    def _check_size(self, size: int, limit: int) -> None:
        if size <= limit:
            return
        raise FileTooLarge(
            "файл слишком большой: "
            f"{size / MEGABYTE:.1f} МБ (лимит {self.settings.download_limit_mb} МБ)"
        )
