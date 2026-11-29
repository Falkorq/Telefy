# Automated gates for local development and CI. Live Telegram/Spotify gates
# (test channel, production switch) are manual and require real credentials;
# see docs/RUNBOOK.md.
$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Invoke-Gate {
    param(
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][scriptblock]$Command
    )
    Write-Host "==> $Label"
    & $Command
    if ($LASTEXITCODE -ne 0) {
        Write-Host (
            "GATE FAILED: $Label (exit $LASTEXITCODE)"
        ) -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

# Validate all six required settings even when .env exists: a copied
# .env.example has empty values and must fail clearly here.
Invoke-Gate "config preflight" { python scripts/gates_preflight.py }

# .env.example carries Docker paths (/data/inbox, /data/state, /app/FONTS)
# that do not exist on a development host. When this checkout has FONTS/,
# point the gates at the local directories instead. Environment variables
# take precedence over .env in Settings.
if (Test-Path -LiteralPath (Join-Path $Root "FONTS") -PathType Container) {
    $env:INBOX_DIR = Join-Path $Root "INBOX"
    $env:STATE_DIR = Join-Path $Root "STATE"
    $env:FONTS_DIR = Join-Path $Root "FONTS"
}

# Stale cards must never let the gate pass on unverified output.
$Preview = Join-Path $Root "STATE/preview"
if (Test-Path -LiteralPath $Preview -PathType Container) {
    Get-ChildItem -LiteralPath $Preview -Filter "*.png" -File |
        Remove-Item -Force
}

Invoke-Gate "ruff check ." { ruff check . }
Invoke-Gate "mypy ." { mypy . }
Invoke-Gate "pytest -q" { pytest -q }
Invoke-Gate "render --dry-run" {
    python -m spotify_bot render --dry-run --out STATE/preview
}
Invoke-Gate "verify preview cards" {
    python scripts/gates_check_previews.py STATE/preview
}

Write-Host "All automated gates passed."
