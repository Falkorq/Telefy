"""Validate the settings the automated gates need before running anything.

The gate scripts run `bot render`, which builds `Settings`. A `.env` may exist
but be incomplete (for example a freshly copied `.env.example`), so the file's
presence alone is not enough: every required setting must be non-empty either
in `.env` or in the process environment.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values

REQUIRED_SETTINGS: tuple[str, ...] = (
    "TG_BOT_TOKEN",
    "TG_CHANNEL_ID",
    "TG_TEST_CHANNEL_ID",
    "TG_OWNER_ID",
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
)


def _is_set(value: str | None) -> bool:
    return value is not None and value.strip() != ""


def missing_settings(root: Path, environ: Mapping[str, str] | None = None) -> list[str]:
    """Names of required settings absent from both `.env` and the environment."""
    env_file = root / ".env"
    file_values: Mapping[str, str | None] = dotenv_values(env_file) if env_file.is_file() else {}
    lookup = os.environ if environ is None else environ
    return [
        name
        for name in REQUIRED_SETTINGS
        if not _is_set(lookup.get(name)) and not _is_set(file_values.get(name))
    ]


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    missing = missing_settings(root)
    if missing:
        print(
            "error: missing required settings in .env/environment: " + ", ".join(missing),
            file=sys.stderr,
        )
        print(
            "Copy .env.example to .env and fill it (never commit .env).",
            file=sys.stderr,
        )
        return 1
    if not (root / ".env").is_file():
        print("note: .env not found; using populated environment variables.")
    print(f"config: {len(REQUIRED_SETTINGS)} required settings present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
