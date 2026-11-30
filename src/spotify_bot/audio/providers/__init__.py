"""The audio provider chain, ordered by settings."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from ...config import Settings
from ...db import Database
from ...models import Track
from .base import AudioProvider
from .local import LocalProvider
from .streamrip import StreamripProvider
from .ytdlp import YtDlpProvider

logger = logging.getLogger(__name__)

UrlLookup = Callable[[Track], Awaitable[list[str]]]

__all__ = [
    "AudioProvider",
    "LocalProvider",
    "StreamripProvider",
    "UrlLookup",
    "YtDlpProvider",
    "build_providers",
]


def build_providers(
    db: Database,
    settings: Settings,
    tmp_dir: Path,
    urls_for_track: UrlLookup | None = None,
) -> list[AudioProvider]:
    """Construct the provider chain in ``settings.provider_order`` order."""
    factories: dict[str, Callable[[], AudioProvider]] = {
        "local": lambda: LocalProvider(db),
        "streamrip": lambda: StreamripProvider(
            tmp_dir,
            settings.streamrip_config,
            urls_for_track,
        ),
        "ytdlp": lambda: YtDlpProvider(
            tmp_dir,
            settings.ytdlp_cookies_file,
            db=db,
            search_results=settings.ytdlp_search_results,
            full_info_top_n=settings.ytdlp_full_info_top_n,
            min_score=settings.ytdlp_min_score,
            duration_tolerance_s=settings.ytdlp_duration_tolerance_s,
            search_cache_ttl_h=settings.ytdlp_search_cache_ttl_h,
            negative_cache_ttl_h=settings.ytdlp_negative_cache_ttl_h,
            bot_check_cooldown_min=settings.ytdlp_bot_check_cooldown_min,
            proxy=settings.ytdlp_proxy,
        ),
    }
    providers: list[AudioProvider] = []
    for name in settings.provider_order:
        factory = factories.get(name.lower())
        if factory is None:
            logger.warning("unknown audio provider %r; skipping", name)
            continue
        providers.append(factory())
    return providers
