"""Logging setup: stdout only, no secrets."""

import logging
import sys


def setup_logging(level: str = "INFO") -> None:
    """Configure process logging to stdout once."""
    numeric = logging.getLevelName(level.upper())
    if not isinstance(numeric, int):
        numeric = logging.INFO
    logging.basicConfig(
        level=numeric,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=False,
    )
    logging.getLogger().setLevel(numeric)
