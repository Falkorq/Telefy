"""Vendor the fonts required by the card renderer.

Build-time only: the bot never downloads fonts at runtime. The script is
idempotent unless ``--force`` is passed.

    python scripts/vendor_material_symbols.py [--fonts-dir FONTS] [--force]

Sources:
    Inter 4.1 static TTF (OFL 1.1) from the official rsms/inter release.
    Material Symbols Rounded variable TTF (Apache 2.0) from Google.
"""

from __future__ import annotations

import argparse
import json
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FONTS_DIR = ROOT / "FONTS"

INTER_ZIP_URL = "https://github.com/rsms/inter/releases/download/v4.1/Inter-4.1.zip"
INTER_MEMBERS = {
    "Inter-Regular.ttf": "extras/ttf/Inter-Regular.ttf",
    "Inter-Medium.ttf": "extras/ttf/Inter-Medium.ttf",
    "Inter-SemiBold.ttf": "extras/ttf/Inter-SemiBold.ttf",
    "Inter-Bold.ttf": "extras/ttf/Inter-Bold.ttf",
}

MATERIAL_FONT_URL = (
    "https://github.com/google/material-design-icons/raw/master/variablefont/"
    "MaterialSymbolsRounded%5BFILL%2CGRAD%2Copsz%2Cwght%5D.ttf"
)
MATERIAL_CODEPOINTS_URL = (
    "https://raw.githubusercontent.com/google/material-design-icons/master/variablefont/"
    "MaterialSymbolsRounded%5BFILL%2CGRAD%2Copsz%2Cwght%5D.codepoints"
)

INTER_LICENSE_URL = "https://raw.githubusercontent.com/rsms/inter/master/LICENSE.txt"
MATERIAL_LICENSE_URL = (
    "https://raw.githubusercontent.com/google/material-design-icons/master/LICENSE"
)

ICON_NAMES = (
    "favorite",
    "queue_music",
    "download",
    "calendar_today",
    "schedule",
    "explicit",
    "album",
    "music_note",
    "graphic_eq",
)


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "spotify-bot-vendor/1.0"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _vendor_inter(fonts_dir: Path, force: bool) -> None:
    missing = [name for name in INTER_MEMBERS if force or not (fonts_dir / name).exists()]
    if not missing:
        print("Inter static fonts already present")
        return
    print(f"Downloading Inter 4.1 ({', '.join(missing)})")
    with tempfile.TemporaryDirectory(prefix="inter-") as temp_dir:
        archive = Path(temp_dir) / "Inter-4.1.zip"
        archive.write_bytes(_download(INTER_ZIP_URL))
        with zipfile.ZipFile(archive) as bundle:
            for name in missing:
                member = INTER_MEMBERS[name]
                data = bundle.read(member)
                _write(fonts_dir / name, data)
                print(f"  wrote {name} ({len(data) // 1024} KiB)")


def _read_codepoints(text: str) -> dict[str, int]:
    found: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in ICON_NAMES:
            found[parts[0]] = int(parts[1], 16)
    missing = sorted(set(ICON_NAMES) - set(found))
    if missing:
        raise SystemExit(f"Material Symbols codepoints are missing: {', '.join(missing)}")
    return found


def _vendor_material(fonts_dir: Path, force: bool) -> None:
    font_path = fonts_dir / "MaterialSymbolsRounded.ttf"
    if force or not font_path.exists():
        print("Downloading Material Symbols Rounded")
        _write(font_path, _download(MATERIAL_FONT_URL))
        print(f"  wrote {font_path.name} ({font_path.stat().st_size // 1024} KiB)")
    else:
        print("Material Symbols font already present")

    codepoints_path = fonts_dir / "material_symbols_codepoints.json"
    print("Downloading Material Symbols codepoints")
    codepoints = _read_codepoints(_download(MATERIAL_CODEPOINTS_URL).decode("utf-8"))
    codepoints_path.write_text(
        json.dumps(dict(sorted(codepoints.items())), indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"  wrote {codepoints_path.name} ({len(codepoints)} icons)")


def _vendor_licenses(fonts_dir: Path, force: bool) -> None:
    licenses = {
        "Inter-OFL.txt": INTER_LICENSE_URL,
        "MaterialSymbols-Apache-2.0.txt": MATERIAL_LICENSE_URL,
    }
    for name, url in licenses.items():
        target = fonts_dir / "LICENSES" / name
        if target.exists() and not force:
            print(f"{name} already present")
            continue
        print(f"Downloading {name}")
        _write(target, _download(url))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fonts-dir", type=Path, default=DEFAULT_FONTS_DIR)
    parser.add_argument("--force", action="store_true", help="replace files that already exist")
    args = parser.parse_args()
    fonts_dir: Path = args.fonts_dir
    fonts_dir.mkdir(parents=True, exist_ok=True)
    _vendor_inter(fonts_dir, args.force)
    _vendor_material(fonts_dir, args.force)
    _vendor_licenses(fonts_dir, args.force)
    print(f"Fonts ready in {fonts_dir}")


if __name__ == "__main__":
    main()
