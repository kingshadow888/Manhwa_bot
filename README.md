# ربات چپتر جدید مانهوا

ربات تلگرامی که سایت‌های مانهوا/مانگا را دوره‌ای چک می‌کند و چپترِ تازه را با لینک مستقیم می‌فرستد.

- **فید کلی**: همه چپترهای جدید منابع (MangaDex و سایت‌های `sites.json`) به چت‌هایی که `/feed on` زده‌اند می‌آید.
- **دنبال کردن سری**: با `/follow` هر سری را جدا دنبال کنید و فقط چپتر جدید همان را بگیرید.
- بدون اعلان تکراری: هر چپتر بر اساس شناسه یکتا یک بار اعلام می‌شود؛ اولین بار فقط وضعیت ثبت می‌شود تا تاریخچه قدیمی سرازیر نشود.

## راه‌اندازی

1. در تلگرام به [@BotFather](https://t.me/BotFather) پیام بدهید، `/newbot` را بزنید و توکن را بردارید.
2. نصب:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env
```

3. توکن را در `.env` بگذارید (مقدار واقعی را فقط در فایل محلی یا Vault نگه دارید):

```ini
TELEGRAM_BOT_TOKEN=<توکن از BotFather>
```

4. اجرا:

```bash
.venv/bin/python -m manhwa_bot.bot
```

ربات با polling کار می‌کند و هر `CHECK_INTERVAL_MINUTES` (پیش‌فرض ۱۵ دقیقه) همه منابع را بررسی می‌کند. برای اجرای دائمی روی سرور از `systemd` یا `tmux` استفاده کنید:

```bash
nohup .venv/bin/python -m manhwa_bot.bot > bot.log 2>&1 &
```

## دستورها

| دستور | کار |
| --- | --- |
| `/latest [منبع]` | تازه‌ترین چپترها (مثلاً `/latest asura`) |
| `/follow <منبع> <لینک>` | دنبال کردن سری، مثل `/follow mangadex https://mangadex.org/title/<شناسه>` |
| `/unfollow <شماره>` | حذف از لیست، شماره از `/list` |
| `/list` | سری‌های دنبال‌شده و آخرین چپتر |
| `/feed on` / `/feed off` | فید کلی روشن/خاموش |
| `/sites` | منابع فعال |
| `/check` | بررسی فوری |

نکته: وقتی سری‌ای را `/follow` می‌کنید، آخرین چپترهای موجود به‌عنوان «دیده‌شده» ثبت می‌شوند و فقط چپترهای بعد از آن اعلان می‌گیرند.

## منابع

### MangaDex

از API رسمی استفاده می‌شود؛ زبان با `MANGADEX_LANG` (پیش‌فرض `en`). شناسه سری را از URL صفحه عنوان بردارید.

### Asura Scans

در `sites.json` با نام `asura` تنظیم شده و صفحه اصلی و صفحه سری را با CSS selector می‌خواند. برای دیدن خروجی بدون تلگرام:

```bash
.venv/bin/python -m manhwa_bot.cli latest asura
.venv/bin/python -m manhwa_bot.cli check
```

### افزودن سایت جدید

در `sites.json` یک آبجکت اضافه کنید:

```json
{
  "name": "mysite",
  "base_url": "https://example.com",
  "latest_url": "https://example.com/latest",
  "list_selector": ".chapter-list a",
  "chapter_regex": "chapter[\\s\\-_#]*([0-9]+(?:\\.[0-9]+)?)",
  "chapter_url_regex": "/series/(?P<slug>[^/]+)/chapter/(?P<chapter>[^/]+)",
  "series_url_template": "{base}/series/{slug}",
  "referer": true,
  "warmup": true,
  "enabled": true
}
```

- `list_selector`: سلکتور CSS لینک‌های چپتر در صفحه فهرست.
- `chapter_url_regex`: نام‌گذاری گروهی `slug`/`chapter` برای استخراج شناسه سری و شماره چپتر از URL؛ اگر خالی باشد از متن لینک و مسیر URL استفاده می‌شود.
- `series_url_template`: آدرس صفحه سری برای `/follow` و بررسی دنبال‌شده‌ها.
- `warmup`/`referer`: یک بار صفحه اصلی را با Referer می‌گیرد؛ برای سایت‌های پشت Cloudflare لازم است.
- بعد از افزودن، نامش را به `FEED_SOURCES` در `.env` اضافه کنید.

سایت‌هایی که فهرست چپتر را با جاوااسکریپت می‌سازند یا Cloudflare چالش‌دار دارند ممکن است با این روش خوانده نشوند؛ در آن حالت به API عمومی سایت یا Playwright نیاز است.

## محدودیت‌ها و احترام به سایت‌ها

- بین درخواست‌ها `REQUEST_DELAY` ثانیه (پیش‌فرض ۱) فاصله می‌افتد و خطاها با backoff دوباره تلاش می‌شوند.
- بعضی سایت‌ها از اسکرپ خودکار ناراضی‌اند یا شرایط استفاده‌شان اجازه نمی‌دهد؛ قبل از استفاده بررسی کنید. اعلان‌ها فقط لینک صفحه چپتر را می‌فرستند و محتوا را بازنشر نمی‌کنند.

## تست

```bash
.venv/bin/python -m pytest -q
```
