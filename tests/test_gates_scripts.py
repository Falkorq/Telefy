"""Gate helper checks: settings preflight and preview verification."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
REQUIRED_SETTINGS = (
    "TG_BOT_TOKEN",
    "TG_CHANNEL_ID",
    "TG_TEST_CHANNEL_ID",
    "TG_OWNER_ID",
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET",
)
EXPECTED_NAMES = (
    "card-01-normal.png",
    "card-02-long-title.png",
    "card-03-no-cover.png",
)


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPT_DIR / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _settings() -> dict[str, str]:
    return {name: "test-value" for name in REQUIRED_SETTINGS}


def _write_env(root: Path, values: dict[str, str]) -> None:
    text = "".join(f"{key}={value}\n" for key, value in values.items())
    (root / ".env").write_text(text, encoding="utf-8")


def _write_card(path: Path, size: tuple[int, int] = (1440, 1080)) -> None:
    Image.new("RGB", size, (249, 249, 255)).save(path, format="PNG")


def test_preflight_requires_every_setting_even_with_env_file(
    tmp_path: Path,
) -> None:
    preflight = _load("gates_preflight")
    values = _settings()
    values.pop("SPOTIFY_CLIENT_SECRET")
    _write_env(tmp_path, values)

    assert preflight.missing_settings(tmp_path, {}) == ["SPOTIFY_CLIENT_SECRET"]


def test_preflight_rejects_blank_env_values(tmp_path: Path) -> None:
    preflight = _load("gates_preflight")
    values = _settings()
    values["TG_BOT_TOKEN"] = "   "
    _write_env(tmp_path, values)

    assert preflight.missing_settings(tmp_path, {}) == ["TG_BOT_TOKEN"]


def test_preflight_accepts_environment_without_env_file(tmp_path: Path) -> None:
    preflight = _load("gates_preflight")

    assert preflight.missing_settings(tmp_path, _settings()) == []


def test_preflight_env_file_fills_missing_environment(tmp_path: Path) -> None:
    preflight = _load("gates_preflight")
    _write_env(tmp_path, _settings())

    assert preflight.missing_settings(tmp_path, {}) == []


def test_check_previews_accepts_exactly_three_cards(tmp_path: Path) -> None:
    checker = _load("gates_check_previews")
    for name in EXPECTED_NAMES:
        _write_card(tmp_path / name)

    ok, message = checker.check_previews(tmp_path)

    assert ok is True
    assert message == "preview cards: 3 PNG verified (1440x1080)"


def test_check_previews_rejects_stale_extra_card(tmp_path: Path) -> None:
    checker = _load("gates_check_previews")
    for name in EXPECTED_NAMES:
        _write_card(tmp_path / name)
    _write_card(tmp_path / "card-99-stale.png")

    ok, message = checker.check_previews(tmp_path)

    assert ok is False
    assert "expected exactly 3 PNGs" in message


def test_check_previews_rejects_wrong_dimensions(tmp_path: Path) -> None:
    checker = _load("gates_check_previews")
    _write_card(tmp_path / EXPECTED_NAMES[0])
    _write_card(tmp_path / EXPECTED_NAMES[1])
    _write_card(tmp_path / EXPECTED_NAMES[2], size=(100, 100))

    ok, message = checker.check_previews(tmp_path)

    assert ok is False
    assert "expected 1440x1080" in message


def test_check_previews_rejects_unexpected_names(tmp_path: Path) -> None:
    checker = _load("gates_check_previews")
    for index in range(3):
        _write_card(tmp_path / f"other-{index}.png")

    ok, message = checker.check_previews(tmp_path)

    assert ok is False
    assert "missing preview cards" in message


def test_check_previews_rejects_missing_directory(tmp_path: Path) -> None:
    checker = _load("gates_check_previews")

    ok, message = checker.check_previews(tmp_path / "missing")

    assert ok is False
    assert "preview directory is missing" in message


def test_gate_scripts_clear_and_verify_previews() -> None:
    powershell = (SCRIPT_DIR / "gates.ps1").read_text(encoding="utf-8")
    bash = (SCRIPT_DIR / "gates.sh").read_text(encoding="utf-8")

    for script in (powershell, bash):
        assert "gates_preflight.py" in script
        assert "gates_check_previews.py" in script
        assert "STATE/preview" in script
        assert "INBOX_DIR" in script
        assert "STATE_DIR" in script
        assert "FONTS_DIR" in script

    assert "Remove-Item" in powershell
    assert "rm -f STATE/preview/*.png" in bash
    assert powershell.index("Remove-Item") < powershell.index("render --dry-run")
    assert powershell.index("render --dry-run") < powershell.index("gates_check_previews.py")
    assert bash.index("rm -f STATE/preview/*.png") < bash.index("render --dry-run")
    assert bash.index("render --dry-run") < bash.index("gates_check_previews.py")
