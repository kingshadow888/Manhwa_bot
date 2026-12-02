#!/usr/bin/env bash
# نصب ربات: ساخت محیط پایتون، نصب وابستگی‌ها و آماده‌سازی فایل تنظیمات
set -euo pipefail

cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"

if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "خطا: $PYTHON پیدا نشد. پایتون ۳.۱۰ یا بالاتر نصب کنید." >&2
    exit 1
fi

if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "خطا: نسخه پایتون باید ۳.۱۰ یا بالاتر باشد (نسخه فعلی: $("$PYTHON" -V 2>&1))." >&2
    exit 1
fi

echo "→ ساخت محیط مجازی در .venv"
if [ ! -d .venv ]; then
    "$PYTHON" -m venv .venv
fi

VENV_PY=".venv/bin/python"

echo "→ به‌روزرسانی pip"
"$VENV_PY" -m pip install --quiet --upgrade pip

echo "→ نصب وابستگی‌ها"
"$VENV_PY" -m pip install --quiet -e ".[dev]"

if [ ! -f .env ]; then
    cp .env.example .env
    echo "→ فایل .env ساخته شد"
else
    echo "→ فایل .env از قبل وجود دارد و دست نمی‌خورد"
fi

if grep -qE '^TELEGRAM_BOT_TOKEN=.+$' .env; then
    echo "✓ توکن تنظیم شده است."
else
    echo
    echo "یک قدم مانده: توکن ربات را در فایل .env بگذارید."
    echo "  ۱) در تلگرام به @BotFather پیام بدهید و /newbot را بزنید"
    echo "  ۲) در .env خط TELEGRAM_BOT_TOKEN=<توکن> را پر کنید"
    echo "  ۳) بعد: ./run.sh"
fi

echo
echo "برای دیدن خروجی بدون تلگرام: .venv/bin/python -m manhwa_bot.cli latest asura"
