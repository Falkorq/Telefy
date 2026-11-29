"""Verify the three dry-run cards before a gate can pass.

The gate clears `STATE/preview/*.png` before rendering, then calls this script.
Exactly three PNGs must exist, all named as the renderer's dry-run fixtures,
and every image must be 1440x1080 (the 4:3 card).
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image

EXPECTED_NAMES: tuple[str, ...] = (
    "card-01-normal.png",
    "card-02-long-title.png",
    "card-03-no-cover.png",
)
EXPECTED_SIZE = (1440, 1080)


def check_previews(directory: Path) -> tuple[bool, str]:
    """Return ``(ok, message)`` for the preview directory."""
    if not directory.is_dir():
        return False, f"preview directory is missing: {directory}"

    cards = sorted(
        path for path in directory.iterdir() if path.is_file() and path.suffix.lower() == ".png"
    )
    if len(cards) != 3:
        return False, (f"expected exactly 3 PNGs in {directory}, found {len(cards)}")

    names = {path.name for path in cards}
    missing = [name for name in EXPECTED_NAMES if name not in names]
    if missing:
        return False, "missing preview cards: " + ", ".join(missing)

    for path in cards:
        try:
            with Image.open(path) as image:
                size = image.size
        except Exception as exc:  # noqa: BLE001 - any unreadable card fails the gate
            return False, f"cannot read {path}: {exc}"
        if size != EXPECTED_SIZE:
            return False, (f"{path.name} is {size[0]}x{size[1]}, expected 1440x1080")

    return True, f"preview cards: {len(cards)} PNG verified (1440x1080)"


def main(argv: list[str]) -> int:
    directory = Path(argv[1]) if len(argv) > 1 else Path("STATE/preview")
    ok, message = check_previews(directory)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
