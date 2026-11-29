# Automated gates for local development and CI. Live Telegram/Spotify gates
# (test channel, production switch) are manual and require real credentials;
# see docs/RUNBOOK.md.
$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$RequiredConfig = @(
    "TG_BOT_TOKEN",
    "TG_CHANNEL_ID",
    "TG_TEST_CHANNEL_ID",
    "TG_OWNER_ID",
    "SPOTIFY_CLIENT_ID",
    "SPOTIFY_CLIENT_SECRET"
)

# `bot render` builds Settings and needs the same configuration as the bot.
# Accept either a populated .env (local development) or the same variables
# injected by the environment (for example `docker compose run`).
if (-not (Test-Path -LiteralPath ".env" -PathType Leaf)) {
    $Missing = @(
        $RequiredConfig | Where-Object {
            [string]::IsNullOrWhiteSpace(
                [Environment]::GetEnvironmentVariable($_)
            )
        }
    )
    if ($Missing.Count -gt 0) {
        Write-Host (
            "error: .env is missing and required settings are not set: " +
            ($Missing -join ", ")
        ) -ForegroundColor Red
        Write-Host (
            "Copy .env.example to .env and fill it (never commit .env)."
        ) -ForegroundColor Red
        exit 1
    }
    Write-Host "note: .env not found; using populated environment variables."
}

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

Invoke-Gate "ruff check ." { ruff check . }
Invoke-Gate "mypy ." { mypy . }
Invoke-Gate "pytest -q" { pytest -q }
Invoke-Gate "render --dry-run" {
    python -m spotify_bot render --dry-run --out STATE/preview
}

$ExpectedCards = @(
    "card-01-normal.png",
    "card-02-long-title.png",
    "card-03-no-cover.png"
)
$MissingCards = @(
    $ExpectedCards | Where-Object {
        -not (Test-Path -LiteralPath (Join-Path "STATE/preview" $_))
    }
)
if ($MissingCards.Count -gt 0) {
    Write-Host (
        "GATE FAILED: render did not produce: " + ($MissingCards -join ", ")
    ) -ForegroundColor Red
    exit 1
}
Write-Host "preview cards: 3 PNG in STATE/preview"

Write-Host "All automated gates passed."
