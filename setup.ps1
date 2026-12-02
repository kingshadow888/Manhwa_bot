$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Error "Python 3.10+ not found. Please install Python and add it to PATH."
    exit 1
}

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Creating virtual environment in .venv..."
    python -m venv .venv
}

$venvPy = ".\.venv\Scripts\python.exe"
Write-Host "Installing dependencies..."
& $venvPy -m pip install --quiet -e ".[dev]"

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Created .env from .env.example"
} else {
    Write-Host ".env already exists; leaving it untouched."
}

$envText = Get-Content ".env" -Raw
if ($envText -match "(?m)^TELEGRAM_BOT_TOKEN=.+$") {
    Write-Host "TELEGRAM_BOT_TOKEN is configured. Run .\run.ps1 to start the bot."
} else {
    Write-Host ""
    Write-Host "One step left: set TELEGRAM_BOT_TOKEN in .env (get it from @BotFather), then run .\run.ps1"
}
