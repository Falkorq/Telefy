"""Allow ``python -m spotify_bot``."""

from __future__ import annotations

import sys


def main() -> None:
    """Dispatch ``run`` to the bot and every other command to Typer."""
    if sys.argv[1:] == ["run"]:
        from .config import get_settings
        from .telegram.bot import run_bot

        run_bot(get_settings())
        return

    from .cli import app

    app()


if __name__ == "__main__":
    main()
