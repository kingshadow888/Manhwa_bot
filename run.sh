#!/usr/bin/env bash
# اجرای ربات چپتر جدید مانهوا
set -euo pipefail

cd "$(dirname "$0")"

VENV_PY=".venv/bin/python"

if [ ! -x "$VENV_PY" ]; then
    echo "اول نصب را اجرا کنید: ./setup.sh" >&2
    exit 1
fi

if [ ! -f .env ]; then
    echo "فایل .env نیست؛ اول ./setup.sh را اجرا کنید." >&2
    exit 1
fi

if ! grep -qE '^TELEGRAM_BOT_TOKEN=.+$' .env; then
    echo "توکن ربات در .env تنظیم نشده است." >&2
    echo "توکن را از @BotFather بگیرید و خط TELEGRAM_BOT_TOKEN=... را در .env پر کنید." >&2
    exit 1
fi

exec "$VENV_PY" -m manhwa_bot.bot "$@"
