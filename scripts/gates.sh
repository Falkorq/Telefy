#!/usr/bin/env bash
# Automated gates for local development and CI. Live Telegram/Spotify gates
# (test channel, production switch) are manual and require real credentials;
# see docs/RUNBOOK.md.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

required_config=(
    TG_BOT_TOKEN
    TG_CHANNEL_ID
    TG_TEST_CHANNEL_ID
    TG_OWNER_ID
    SPOTIFY_CLIENT_ID
    SPOTIFY_CLIENT_SECRET
)

# `bot render` builds Settings and needs the same configuration as the bot.
# Accept either a populated .env (local development) or the same variables
# injected by the environment (for example `docker compose run`).
if [[ ! -f .env ]]; then
    missing=()
    for name in "${required_config[@]}"; do
        if [[ -z "${!name:-}" ]]; then
            missing+=("$name")
        fi
    done
    if (( ${#missing[@]} > 0 )); then
        echo "error: .env is missing and required settings are not set: ${missing[*]}" >&2
        echo "Copy .env.example to .env and fill it (never commit .env)." >&2
        exit 1
    fi
    echo "note: .env not found; using populated environment variables."
fi

run_gate() {
    local label="$1"
    shift
    echo "==> $label"
    if "$@"; then
        return 0
    else
        local status=$?
        echo "GATE FAILED: $label (exit $status)" >&2
        exit "$status"
    fi
}

run_gate "ruff check ." ruff check .
run_gate "mypy ." mypy .
run_gate "pytest -q" pytest -q
run_gate "render --dry-run" \
    python -m spotify_bot render --dry-run --out STATE/preview

expected_cards=(
    card-01-normal.png
    card-02-long-title.png
    card-03-no-cover.png
)
for card in "${expected_cards[@]}"; do
    if [[ ! -f "STATE/preview/$card" ]]; then
        echo "GATE FAILED: render did not produce STATE/preview/$card" >&2
        exit 1
    fi
done
echo "preview cards: 3 PNG in STATE/preview"

echo "All automated gates passed."
