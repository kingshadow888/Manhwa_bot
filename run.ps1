$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$venvPy = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Error "Virtual environment not found. Run .\setup.ps1 first."
    exit 1
}

if (-not (Test-Path ".env")) {
    Write-Error ".env not found. Run .\setup.ps1 first."
    exit 1
}

$envText = Get-Content ".env" -Raw
if ($envText -notmatch "(?m)^TELEGRAM_BOT_TOKEN=.+$") {
    Write-Error "TELEGRAM_BOT_TOKEN is empty in .env. Put your token from @BotFather there first."
    exit 1
}

& $venvPy -m manhwa_bot.bot @args
