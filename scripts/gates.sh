#!/usr/bin/env bash
# Automated gates for local development and CI. Live Telegram/Spotify gates
# (test channel, production switch) are manual and require real credentials;
# see docs/RUNBOOK.md.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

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

# Validate all six required settings even when .env exists: a copied
# .env.example has empty values and must fail clearly here.
run_gate "config preflight" python scripts/gates_preflight.py

# .env.example carries Docker paths (/data/inbox, /data/state, /app/FONTS)
# that do not exist on a development host. When this checkout has FONTS/,
# point the gates at the local directories instead. Environment variables
# take precedence over .env in Settings.
host_path() {
    if command -v cygpath >/dev/null 2>&1; then
        cygpath -w "$1"
    else
        printf '%s' "$1"
    fi
}
if [[ -d "$ROOT/FONTS" ]]; then
    export INBOX_DIR="$(host_path "$ROOT/INBOX")"
    export STATE_DIR="$(host_path "$ROOT/STATE")"
    export FONTS_DIR="$(host_path "$ROOT/FONTS")"
fi

# Stale cards must never let the gate pass on unverified output.
rm -f STATE/preview/*.png

run_gate "ruff check ." ruff check .
run_gate "mypy ." mypy .
run_gate "pytest -q" pytest -q
run_gate "render --dry-run" \
    python -m spotify_bot render --dry-run --out STATE/preview
run_gate "verify preview cards" \
    python scripts/gates_check_previews.py STATE/preview

echo "All automated gates passed."
