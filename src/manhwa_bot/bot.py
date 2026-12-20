"""Telegram bot: buttons, auto-checks, link auto-detect, /follow, /list, /new, /latest, /check."""

from __future__ import annotations

import hashlib
import html
import logging
import re
import shutil
from datetime import datetime, timedelta, timezone, tzinfo
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from manhwa_bot.config import Settings, load_settings
from manhwa_bot.downloader import DownloadError, download_chapter_zip
from manhwa_bot.engine import (
    ChatNotification,
    CheckReport,
    UpdateEngine,
    looks_like_new_work,
    split_series_key,
)
from manhwa_bot.http import Fetcher, FetchError
from manhwa_bot.models import Chapter, Series
from manhwa_bot.search import SearchResult, extract_title_query_from_url, search_alternatives
from manhwa_bot.sources import CssSiteSource, GenericSiteSource, Source, build_sources
from manhwa_bot.storage import StateStore

logger = logging.getLogger(__name__)

_KNOWN_BLOCKED_HOSTS = frozenset({"comix.to", "comix.li", "comix.ws"})

PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
MANGADEX_URL_RE = re.compile(r"mangadex\.org/(?:title|chapter)/([0-9a-f-]{36})", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

BTN_LIST = "📚 کارهای من"
BTN_NEW = "🆕 کارهای جدید الان"
BTN_ADD = "➕ اضافه کردن کار"
BTN_CHECK = "🔍 چک کردن الان"
BTN_SITES = "🌐 سایت‌ها"
BTN_SETTINGS = "⚙️ وضعیت و تنظیمات"

MAIN_MENU = ReplyKeyboardMarkup(
    [
        [BTN_LIST, BTN_NEW],
        [BTN_ADD, BTN_CHECK],
        [BTN_SITES, BTN_SETTINGS],
    ],
    resize_keyboard=True,
)


def fa(value: str | int) -> str:
    return str(value).translate(PERSIAN_DIGITS)


def esc(value: str | None) -> str:
    return html.escape(value or "", quote=False)


def format_interval_fa(minutes: int, align_hour: int | None = None) -> str:
    if minutes >= 60 and minutes % 60 == 0:
        hours = minutes // 60
        base = f"هر {fa(hours)} ساعت یه بار"
    else:
        base = f"هر {fa(minutes)} دقیقه یه بار"
    if align_hour is not None and minutes >= 60 and minutes % 60 == 0:
        hours = minutes // 60
        if hours == 2:
            parity = "زوج (۰۰:۰۰، ۰۲:۰۰، ...)" if align_hour % 2 == 0 else "فرد (۰۱:۰۰، ۰۳:۰۰، ...)"
            return f"{base} (رأس ساعت‌های {parity})"
        return f"{base} (شروع از ساعت {fa(f'{align_hour:02d}:00')})"
    return base


def resolve_timezone(tz_name: str) -> tzinfo:
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            if tz_name.lower() == "asia/tehran":
                return timezone(timedelta(hours=3, minutes=30), name="IRST")
    return datetime.now().astimezone().tzinfo or timezone.utc


def seconds_until_next_aligned_run(
    interval_minutes: int,
    align_hour: int | None = 0,
    tz: tzinfo | None = None,
    now: datetime | None = None,
) -> float:
    """Return seconds until the next aligned tick strictly after `now`."""
    if align_hour is None or interval_minutes <= 0:
        return 30.0
    tz = tz or timezone.utc
    current = (now or datetime.now(tz)).astimezone(tz)
    anchor = current.replace(hour=align_hour % 24, minute=0, second=0, microsecond=0)
    step = timedelta(minutes=interval_minutes)
    while anchor >= current:
        anchor -= step
    next_tick = anchor
    while next_tick <= current:
        next_tick += step
    return max(10.0, (next_tick - current).total_seconds())


def _host(url: str) -> str:
    netloc = urlparse(url).netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    return netloc


def detect_source_from_url(url: str, sources: dict[str, Source]) -> str | None:
    host = _host(url)
    if not host:
        return None
    if "mangadex.org" in host and "mangadex" in sources:
        return "mangadex"
    for name, source in sources.items():
        if isinstance(source, CssSiteSource):
            site_host = _host(source.config.base_url)
            if site_host and (host == site_host or host.endswith("." + site_host)):
                return name
    return None


def chapter_message(
    chapter: Chapter,
    series_url: str = "",
    *,
    is_new_series: bool = False,
    series_title_override: str = "",
) -> str:
    prefix = "🆕 کار جدید: " if is_new_series else "📖 "
    display_title = series_title_override or chapter.series_title
    heading = f"{prefix}<b>{esc(display_title)}</b>"
    label = chapter.chapter_label or "?"
    lines = [
        heading,
        "━━━━━━━━━━━━━━",
        f"🌐 منبع: <code>{esc(chapter.source)}</code>",
        f"✨ چپتر {esc(fa(label))} منتشر شد",
    ]
    extra_title = chapter.title.strip()
    if (
        extra_title
        and len(extra_title) > 2
        and not extra_title.lower().startswith("chapter")
        and extra_title.lower() != display_title.lower()
    ):
        lines.append(f"📝 عنوان: {esc(extra_title)}")
    lines.append(f'🔗 <a href="{html.escape(chapter.url, quote=True)}">خواندن چپتر</a>')
    if series_url:
        lines.append(f'📌 <a href="{html.escape(series_url, quote=True)}">صفحه سری</a>')
    return "\n".join(lines)


def notification_message(notification: ChatNotification) -> str:
    if len(notification.chapters) == 1:
        return chapter_message(
            notification.chapters[0],
            notification.series_url,
            is_new_series=notification.is_new_series,
            series_title_override=notification.series_title,
        )
    prefix = "🆕 کار جدید: " if notification.is_new_series else "📚 "
    source_name = notification.chapters[0].source if notification.chapters else ""
    lines = [
        f"{prefix}<b>{esc(notification.series_title)}</b> — "
        f"{fa(len(notification.chapters))} چپتر جدید",
        "━━━━━━━━━━━━━━",
    ]
    if source_name:
        lines.append(f"🌐 منبع: <code>{esc(source_name)}</code>")
    for chapter in notification.chapters:
        label = esc(fa(chapter.chapter_label or "?"))
        lines.append(
            f'• چپتر {label} — <a href="{html.escape(chapter.url, quote=True)}">خواندن</a>'
        )
    if notification.series_url:
        lines.append(
            f'📌 <a href="{html.escape(notification.series_url, quote=True)}">صفحه سری</a>'
        )
    return "\n".join(lines)


def parse_follow_args(args: list[str]) -> tuple[str, str] | None:
    if len(args) < 2:
        return None
    source = args[0].strip().lower()
    reference = " ".join(args[1:]).strip()
    return source, reference


def series_reference(reference: str) -> str:
    match = MANGADEX_URL_RE.search(reference)
    if match:
        return match.group(1)
    return reference.strip()


def _key_token(series_key: str) -> str:
    return hashlib.sha1(series_key.encode("utf-8")).hexdigest()[:12]


class ManhwaBot:
    def __init__(self, settings: Settings) -> None:
        settings.validate()
        self.settings = settings
        self.storage = StateStore(settings.state_path)
        self.fetcher = Fetcher(
            timeout=settings.http_timeout, retries=settings.http_retries
        )
        self.sources = build_sources(
            self.fetcher,
            settings.sites_path,
            mangadex_enabled=True,
            mangadex_lang=settings.mangadex_lang,
            max_chapters=settings.max_chapters_per_series,
        )
        self.sources["auto"] = GenericSiteSource(self.fetcher)
        self.engine = UpdateEngine(self.storage, self.sources, settings)
        self._action_keys: dict[str, str] = {}
        self._active_downloads: set[tuple[int, str]] = set()
        self.application = (
            Application.builder()
            .token(settings.bot_token)
            .post_init(self.post_init)
            .post_shutdown(self.post_shutdown)
            .build()
        )
        self._register()

    # helpers ---------------------------------------------------------------

    def _register_action_key(self, series_key: str) -> str:
        token = _key_token(series_key)
        self._action_keys[token] = series_key
        return token

    def _register_download_target(self, chapter: Chapter, series_title: str) -> str:
        token = _key_token(f"{chapter.source}:{chapter.url}")
        self.storage.save_download(
            token,
            {
                "source": chapter.source,
                "url": chapter.url,
                "title": series_title or chapter.series_title,
                "label": chapter.chapter_label or "?",
            },
        )
        return token

    def _source_label(self, name: str) -> str:
        source = self.sources.get(name)
        if isinstance(source, CssSiteSource):
            return source.config.extra.get("label") or source.config.name
        return "MangaDex" if name == "mangadex" else name

    def _notification_markup(self, notification: ChatNotification) -> InlineKeyboardMarkup | None:
        rows: list[list[InlineKeyboardButton]] = []
        link_row: list[InlineKeyboardButton] = []
        if len(notification.chapters) == 1 and notification.chapters[0].url:
            link_row.append(
                InlineKeyboardButton("📖 خوندن چپتر", url=notification.chapters[0].url)
            )
        if notification.series_url:
            link_row.append(InlineKeyboardButton("📌 صفحه کار", url=notification.series_url))
        if link_row:
            rows.append(link_row)

        if len(notification.chapters) == 1 and notification.chapters[0].url:
            tok = self._register_download_target(
                notification.chapters[0], notification.series_title
            )
            rows.append(
                [InlineKeyboardButton("📥 دانلود زیپ چپتر", callback_data=f"dl:{tok}")]
            )
        elif len(notification.chapters) > 1:
            dl_row: list[InlineKeyboardButton] = []
            for ch in notification.chapters[:5]:
                if not ch.url:
                    continue
                tok = self._register_download_target(ch, notification.series_title)
                lbl = fa(ch.chapter_label or "?")
                dl_row.append(InlineKeyboardButton(f"📥 چپتر {lbl}", callback_data=f"dl:{tok}"))
                if len(dl_row) == 3:
                    rows.append(dl_row)
                    dl_row = []
            if dl_row:
                rows.append(dl_row)

        if (
            notification.is_new_series
            and notification.series_key
            and notification.series_key not in self.storage.follows(notification.chat_id)
        ):
            token = self._register_action_key(notification.series_key)
            rows.append(
                [InlineKeyboardButton("➕ فالو کردن این کار", callback_data=f"flw:{token}")]
            )
        return InlineKeyboardMarkup(rows) if rows else None

    def _settings_text_and_markup(self, chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
        chat = self.storage.chat(chat_id)
        feed_on = bool(chat.get("feed"))
        follows_count = len(chat.get("follows", []))
        interval_txt = format_interval_fa(
            self.settings.interval_minutes, self.settings.check_align_hour
        )
        feed_badge = "🟢 روشن" if feed_on else "🔴 خاموش"
        mode_txt = "فقط کارهای جدید (چپتر ۱)" if self.settings.feed_new_series_only else "همه چپترهای جدید"
        active_count = sum(1 for name in self.sources if name != "auto")
        text = (
            "⚙️ <b>وضعیت و تنظیمات ربات</b>\n"
            "━━━━━━━━━━━━━━\n"
            f"⏰ بررسی خودکار: <b>{interval_txt}</b>\n"
            f"🔔 اعلان کارهای جدید: <b>{feed_badge}</b>\n"
            f"🎯 حالت فید: {mode_txt}\n"
            f"📚 کارهای فالوشده: <b>{fa(follows_count)}</b>\n"
            f"🌐 سایت‌های فعال: <b>{fa(active_count)}</b> (+ شناسایی خودکار)\n\n"
            "خیالت راحت، من خودم سر وقت همه سایت‌ها رو چک می‌کنم و خبر میدم."
        )
        toggle_label = (
            "🔕 خاموش کردن اعلان کارهای جدید" if feed_on else "🔔 روشن کردن اعلان کارهای جدید"
        )
        toggle_data = "feed:off" if feed_on else "feed:on"
        markup = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(toggle_label, callback_data=toggle_data)],
                [InlineKeyboardButton("🔍 همین الان یه چک بکن", callback_data="do:check")],
            ]
        )
        return text, markup

    # setup -----------------------------------------------------------------

    def _register(self) -> None:
        handlers = {
            "start": self.cmd_start,
            "help": self.cmd_help,
            "new": self.cmd_new,
            "latest": self.cmd_latest,
            "follow": self.cmd_follow,
            "unfollow": self.cmd_unfollow,
            "list": self.cmd_list,
            "feed": self.cmd_feed,
            "sites": self.cmd_sites,
            "status": self.cmd_settings,
            "check": self.cmd_check,
        }
        for name, callback in handlers.items():
            self.application.add_handler(CommandHandler(name, callback))
        self.application.add_handler(CallbackQueryHandler(self.on_callback))
        self.application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self.on_text)
        )

    async def post_init(self, application: Application) -> None:
        await application.bot.set_my_commands(
            [
                BotCommand("start", "منوی اصلی و شروع"),
                BotCommand("list", "لیست کارهای فالوشده"),
                BotCommand("new", "کارهای جدید (چپتر ۱) روی سایت‌ها"),
                BotCommand("follow", "اضافه کردن کار جدید به لیستت"),
                BotCommand("unfollow", "حذف کار از لیست"),
                BotCommand("status", "وضعیت چک خودکار و تنظیمات"),
                BotCommand("sites", "لیست سایت‌های فعال"),
                BotCommand("check", "چک کردن فوری"),
                BotCommand("latest", "آخرین چپترهای منتشرشده"),
                BotCommand("help", "راهنما"),
            ]
        )
        interval = self.settings.interval_minutes * 60
        tz = resolve_timezone(self.settings.check_timezone)
        first_delay = seconds_until_next_aligned_run(
            self.settings.interval_minutes, self.settings.check_align_hour, tz=tz
        )
        next_at = datetime.now(tz) + timedelta(seconds=first_delay)
        application.job_queue.run_repeating(
            self._scheduled_check, interval=interval, first=first_delay, name="chapter-check"
        )
        logger.info(
            "بررسی خودکار هر %s دقیقه اجرا می‌شود (بررسی بعدی: %s)",
            self.settings.interval_minutes,
            next_at.strftime("%Y-%m-%d %H:%M %Z"),
        )

    async def post_shutdown(self, application: Application) -> None:
        await self.fetcher.close()

    # scheduled work --------------------------------------------------------

    async def _scheduled_check(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        try:
            report = await self.engine.check()
        except Exception:  # pragma: no cover - defensive
            logger.exception("بررسی زمان‌بندی‌شده شکست خورد")
            return
        for error in report.errors:
            logger.warning("خطای بررسی: %s", error)
        await self._deliver(report)

    async def _deliver(self, report: CheckReport) -> None:
        for notification in report.notifications:
            try:
                await self.application.bot.send_message(
                    chat_id=notification.chat_id,
                    text=notification_message(notification),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=self._notification_markup(notification),
                )
            except Exception as exc:  # pragma: no cover - network dependent
                logger.warning("ارسال به %s ناموفق بود: %s", notification.chat_id, exc)

    # core follow helper ----------------------------------------------------

    async def _follow_single(
        self, chat_id: int, source_name: str, reference: str
    ) -> tuple[bool, str]:
        source = self.sources.get(source_name)
        if source is None:
            return False, f"❌ منبع «{esc(source_name)}» رو ندارم. از دکمه «{BTN_SITES}» سایت‌های فعال رو ببین."
        try:
            series = await source.resolve_series(series_reference(reference))
            chapters = await source.series_chapters(series.series_id)
        except (FetchError, ValueError) as exc:
            return False, f"❌ نتونستم این لینک رو بخونم: {esc(str(exc))}"
        if not series.title and chapters:
            series = Series(series.source, series.series_id, chapters[0].series_title, series.url)

        key = series.key
        added = self.storage.add_follow(chat_id, key)
        self.storage.remember_series(key, series.title, series.url, source_name)
        if chapters:
            self.storage.mark_seen(key, chapters)

        if not added:
            return False, f"ℹ️ «<b>{esc(series.title)}</b>» از قبل تو لیستت هست."

        latest = (
            f"آخرین چپتر فعلی: <b>{esc(fa(chapters[0].chapter_label or '?'))}</b>"
            if chapters
            else "هنوز چپتری روش ثبت نشده"
        )
        return (
            True,
            f"✅ «<b>{esc(series.title)}</b>» به لیستت اضافه شد!\n"
            f"🌐 منبع: <code>{esc(source_name)}</code> | {latest}\n"
            "از این به بعد چپتر جدیدش بیاد خودم خبرت می‌کنم.",
        )

    async def _follow_url_with_fallback(
        self, chat_id: int, url: str
    ) -> tuple[bool, str, list[list[InlineKeyboardButton]]]:
        """Try known source -> auto-detect generic site -> manhwa/manhua search suggestions."""
        detected = detect_source_from_url(url, self.sources)
        if detected:
            ok, msg = await self._follow_single(chat_id, detected, url)
            if ok:
                return True, msg, []
            # If a known site failed to read, still offer search alternatives below
            fail_reason = msg
        else:
            host = _host(url)
            is_blocked_known = any(
                host == b or host.endswith("." + b) for b in _KNOWN_BLOCKED_HOSTS
            )
            if is_blocked_known:
                fail_reason = f"⚠️ سایت <code>{esc(host)}</code> پشت Cloudflare است و مستقیم باز نمی‌شود."
            else:
                ok, msg = await self._follow_single(chat_id, "auto", url)
                if ok:
                    return (
                        True,
                        msg + "\n✨ <i>(این سایت به‌صورت خودکار شناسایی و ثبت شد)</i>",
                        [],
                    )
                fail_reason = msg

        query = extract_title_query_from_url(url)
        if not query:
            return False, fail_reason, []
        enabled = {n for n in self.sources if n != "auto"}
        results: list[SearchResult] = await search_alternatives(
            self.fetcher, query, enabled_sources=enabled, limit_per_site=2, max_total=5
        )
        if not results:
            return (
                False,
                f"{fail_reason}\n\n🔎 برای «{esc(query)}» هم معادلی تو سایت‌های مانهوا/مانها پیدا نکردم.",
                [],
            )
        lines = [
            fail_reason,
            "",
            f"🔎 ولی برای «<b>{esc(query)}</b>» این گزینه‌ها رو تو منابع مانهوا/مانها پیدا کردم:",
        ]
        buttons: list[list[InlineKeyboardButton]] = []
        for idx, item in enumerate(results, start=1):
            link = html.escape(item.url, quote=True)
            lines.append(
                f"{fa(idx)}. <a href=\"{link}\">{esc(item.title)}</a> <i>({esc(item.source)})</i>"
            )
            tok = _key_token(f"sf:{item.source}:{item.url}")
            self.storage.save_action(tok, {"source": item.source, "url": item.url})
            short_title = item.title[:28] + ("…" if len(item.title) > 28 else "")
            buttons.append(
                [
                    InlineKeyboardButton(
                        f"➕ {short_title} ({item.source})", callback_data=f"sf:{tok}"
                    )
                ]
            )
        return False, "\n".join(lines), buttons

    # commands --------------------------------------------------------------

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        self.storage.register_chat(chat_id, default_feed=True)
        chat = self.storage.chat(chat_id)
        feed_state = "🟢 روشن" if chat.get("feed") else "🔴 خاموش"
        interval_txt = format_interval_fa(
            self.settings.interval_minutes, self.settings.check_align_hour
        )
        active_count = sum(1 for name in self.sources if name != "auto")
        text = (
            "سلام! 👋 خوش اومدی.\n\n"
            "خیالت راحت باشه، لازم نیست خودت مدام سایت‌ها رو چک کنی:\n"
            f"• ⏰ <b>{interval_txt} خودکار</b> همه سایت‌ها رو می‌گردم.\n"
            "• 🆕 هر <b>کار جدیدی</b> (چپتر ۱) اضافه بشه، سریع همینجا بهت خبر میدم.\n"
            "• 📖 از <b>کارهایی که فالو کردی</b> چپتر تازه بیاد، بلافاصله می‌فرستم.\n\n"
            "➕ <b>چطوری کارهای خودت رو اضافه کنی؟</b>\n"
            "فقط لینک صفحه مانهوا رو همینجا بفرست (حتی چندتا لینک با هم!) — خودم می‌فهمم مال کدوم سایته و فالوش می‌کنم.\n\n"
            f"🔔 اعلان کارهای جدید: <b>{feed_state}</b>\n"
            f"🌐 سایت‌های فعال: <b>{fa(active_count)} سایت</b> (+ شناسایی خودکار سایت‌های جدید)"
        )
        await update.message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=MAIN_MENU
        )

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        interval_txt = format_interval_fa(
            self.settings.interval_minutes, self.settings.check_align_hour
        )
        text = (
            "📌 <b>راهنمای سریع</b>\n"
            "━━━━━━━━━━━━━━\n"
            f"من {interval_txt} خودکار سایت‌ها رو چک می‌کنم؛ نیازی به کار دستی نیست.\n\n"
            "• <b>فالو کردن کارهای خودت:</b> فقط لینک صفحه مانهوا رو تو چت بفرست (تکی یا چندتایی). "
            "یا از دستور <code>/follow لینک</code> استفاده کن.\n"
            f"• <b>{BTN_LIST}:</b> دیدن و حذف کارهایی که فالو کردی.\n"
            f"• <b>{BTN_NEW}:</b> نشون دادن کارهای جدیدی (چپتر ۱) که الان رو سایت‌ها هستن.\n"
            f"• <b>{BTN_CHECK}:</b> اگه خواستی خارج از نوبت همین الان چک کنم.\n"
            f"• <b>{BTN_SETTINGS}:</b> روشن/خاموش کردن اعلان کارهای جدید.\n"
            "• <b>📥 دانلود زیپ:</b> زیر پیام چپتر جدید روی دکمه دانلود بزن تا فایل زیپش رو برات بفرستم.\n"
            "• <code>/latest نام_سایت</code>: دیدن آخرین چپترهای یک سایت خاص."
        )
        await update.message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=MAIN_MENU
        )

    async def cmd_sites(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.sources:
            await update.message.reply_text(
                "فعلاً هیچ سایتی فعال نیست؛ فایل sites.json رو چک کن.", reply_markup=MAIN_MENU
            )
            return
        lines = ["🌐 <b>سایت‌هایی که الان چک می‌کنم</b>", "━━━━━━━━━━━━━━"]
        for name in sorted(self.sources):
            if name == "auto":
                continue
            source = self.sources[name]
            if isinstance(source, CssSiteSource):
                url = source.config.base_url
                lines.append(f'• <code>{esc(name)}</code> — <a href="{html.escape(url, quote=True)}">{esc(_host(url))}</a>')
            else:
                lines.append('• <code>mangadex</code> — <a href="https://mangadex.org">mangadex.org</a>')
        lines.append("\n💡 برای فالو کردن، لینک هر سایتی رو بفرست؛ سایت‌های جدید رو هم خودکار تشخیص می‌دم و اگه باز نشد، معادلش رو تو منابع مانهوا/مانها جستجو می‌کنم!")
        await update.message.reply_text(
            "\n".join(lines),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=MAIN_MENU,
        )

    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        text, markup = self._settings_text_and_markup(chat_id)
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        status_msg = await update.message.reply_text("دارم دنبال کارهای جدید (چپتر ۱) تو سایت‌ها می‌گردم… 🔎")
        found_sections: list[str] = []
        for source_name in self.settings.feed_sources:
            source = self.sources.get(source_name)
            if source is None:
                continue
            try:
                chapters = await source.latest_chapters()
            except Exception:
                continue
            by_series: dict[str, list[Chapter]] = {}
            for ch in chapters:
                by_series.setdefault(ch.series_key, []).append(ch)
            new_works: list[Chapter] = []
            for series_chapters in by_series.values():
                if looks_like_new_work(
                    series_chapters, max_chapter=self.settings.new_series_max_chapter
                ):
                    new_works.append(series_chapters[0])
            if new_works:
                lines = [f"🌐 <b>{esc(source_name)}</b>"]
                for ch in new_works[:8]:
                    label = esc(fa(ch.chapter_label or "?"))
                    link = html.escape(ch.url, quote=True)
                    lines.append(f'• <a href="{link}">{esc(ch.series_title)}</a> — چپتر {label}')
                found_sections.append("\n".join(lines))

        if not found_sections:
            await status_msg.edit_text(
                "الان تو صفحه اول سایت‌ها کار جدیدی با چپتر ۱ پیدا نکردم 👍\n"
                "نگران نباش، خودم خودکار هر چند ساعت چک می‌کنم و هر وقت کار جدیدی بیاد خبرت می‌کنم."
            )
            return

        header = "🆕 <b>کارهای جدیدی که الان رو سایت‌ها پیدا کردم (چپتر ۱ تا ۳):</b>\n━━━━━━━━━━━━━━\n\n"
        body = "\n\n".join(found_sections)
        text = (header + body)[:4000]
        await status_msg.edit_text(
            text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )

    async def cmd_latest(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        name = (context.args[0].strip().lower() if context.args else "") or None
        sources = [name] if name else list(self.settings.feed_sources)
        messages: list[str] = []
        for source_name in sources:
            source = self.sources.get(source_name)
            if source is None:
                messages.append(f"منبع «{esc(source_name)}» فعال نیست. /sites رو ببین.")
                continue
            try:
                chapters = await source.latest_chapters()
            except (FetchError, ValueError) as exc:
                messages.append(f"از {esc(source_name)} نتونستم بگیرم: {esc(str(exc))}")
                continue
            if not chapters:
                messages.append(f"{esc(source_name)}: چپتری پیدا نشد.")
                continue
            lines = [f"🌐 <b>آخرین چپترهای {esc(source_name)}</b>"]
            for chapter in chapters[:6]:
                label = esc(fa(chapter.chapter_label or "?"))
                link = html.escape(chapter.url, quote=True)
                lines.append(
                    f'• <a href="{link}">{esc(chapter.series_title)}</a> — چپتر {label}'
                )
            messages.append("\n".join(lines))
        if not messages:
            await update.message.reply_text("هیچ منبعی تنظیم نشده! /sites رو ببین.")
            return
        text = "\n\n".join(messages)
        if len(text) > 4000:
            text = text[:3960] + "\n\n… (برای دیدن کامل یک سایت بزن: /latest asura)"
        await update.message.reply_text(
            text, parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=MAIN_MENU
        )

    async def cmd_follow(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        args = context.args or []
        if not args:
            await update.message.reply_text(
                "کافیه لینک صفحه مانهوا رو همینجا بفرستی! مثلاً:\n"
                "<code>https://asurascans.com/comics/...</code>\n\n"
                "حتی می‌تونی چندتا لینک رو با هم بفرستی تا همه رو یک‌جا برات فالو کنم.",
                parse_mode=ParseMode.HTML,
                reply_markup=MAIN_MENU,
            )
            return

        if len(args) == 1 and args[0].startswith(("http://", "https://")):
            url = args[0].strip()
            wait_msg = await update.message.reply_text("یه لحظه، دارم چک می‌کنم… ⏳")
            _, reply, buttons = await self._follow_url_with_fallback(chat_id, url)
            await wait_msg.edit_text(
                reply,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup(buttons) if buttons else None,
            )
            return
        else:
            parsed = parse_follow_args(args)
            if parsed is None:
                await update.message.reply_text(
                    "یا مستقیم لینک رو بفرست، یا این‌طوری بزن:\n"
                    "/follow asura https://asurascans.com/comics/…",
                    reply_markup=MAIN_MENU,
                )
                return
            source_name, reference = parsed

        wait_msg = await update.message.reply_text("یه لحظه، دارم چک می‌کنم… ⏳")
        _, reply = await self._follow_single(chat_id, source_name, reference)
        await wait_msg.edit_text(reply, parse_mode=ParseMode.HTML)

    def _resolve_follow_key(self, chat_id: int, token: str) -> str | None:
        follows = self.storage.follows(chat_id)
        if token.isdigit():
            index = int(token) - 1
            if 0 <= index < len(follows):
                return follows[index]
        if token in follows:
            return token
        matches = [key for key in follows if key.endswith(token) or token in key]
        return matches[0] if len(matches) == 1 else None

    async def cmd_unfollow(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        if not context.args:
            await update.message.reply_text(
                "شماره کار رو از «📚 کارهای من» ببین و بزن، مثلاً: /unfollow 2\n"
                "یا مستقیم روی دکمه حذف زیر لیست بزن.",
                reply_markup=MAIN_MENU,
            )
            return
        token = " ".join(context.args).strip()
        if token in {"all", "همه"}:
            for key in list(self.storage.follows(chat_id)):
                self.storage.remove_follow(chat_id, key)
            await update.message.reply_text("همه کارها از لیستت پاک شدن 👍", reply_markup=MAIN_MENU)
            return
        key = self._resolve_follow_key(chat_id, token)
        if key is None or not self.storage.remove_follow(chat_id, key):
            await update.message.reply_text("همچین کاری تو لیستت پیدا نکردم! «📚 کارهای من» رو ببین.")
            return
        info = self.storage.series_info(key) or {}
        await update.message.reply_text(
            f"🗑 از لیستت حذف شد: {info.get('title') or key}", reply_markup=MAIN_MENU
        )

    def _build_list_message(self, chat_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
        follows = self.storage.follows(chat_id)
        chat = self.storage.chat(chat_id)
        feed_state = "🟢 روشن" if chat.get("feed") else "🔴 خاموش"
        if not follows:
            text = (
                "📚 <b>لیست کارهای تو فعلاً خالیه!</b>\n"
                f"🔔 اعلان کارهای جدید: {feed_state}\n\n"
                "برای اضافه کردن، فقط لینک هر مانهوایی که می‌خونی رو همینجا بفرست (تکی یا چندتایی)."
            )
            return text, None

        lines = [
            f"📚 <b>کارهایی که دنبال می‌کنی ({fa(len(follows))} تا)</b>",
            f"🔔 اعلان کارهای جدید: {feed_state}",
            "━━━━━━━━━━━━━━",
        ]
        buttons: list[list[InlineKeyboardButton]] = []
        row: list[InlineKeyboardButton] = []
        for index, key in enumerate(follows, start=1):
            info = self.storage.series_info(key) or {}
            source_name, _ = split_series_key(key)
            title = esc(info.get("title") or key)
            url = info.get("url") or ""
            name = f'<a href="{html.escape(url, quote=True)}">{title}</a>' if url else title
            last = info.get("last") or ""
            suffix = f" — چپتر {esc(fa(last))}" if last else ""
            lines.append(f"{fa(index)}. {name}{suffix} <i>({esc(source_name)})</i>")
            if index <= 12:
                tok = self._register_action_key(key)
                row.append(InlineKeyboardButton(f"🗑 حذف {fa(index)}", callback_data=f"unf:{tok}"))
                if len(row) == 3:
                    buttons.append(row)
                    row = []
        if row:
            buttons.append(row)
        if len(follows) > 12:
            lines.append("\nبرای حذف شماره‌های بالاتر بزن: <code>/unfollow شماره</code>")
        markup = InlineKeyboardMarkup(buttons) if buttons else None
        return "\n".join(lines), markup

    async def cmd_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        text, markup = self._build_list_message(chat_id)
        await update.message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=markup or MAIN_MENU,
        )

    async def cmd_feed(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        wants = context.args[0].strip().lower() if context.args else ""
        if wants not in {"on", "off"}:
            text, markup = self._settings_text_and_markup(chat_id)
            await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            return
        enabled = wants == "on"
        self.storage.set_feed(chat_id, enabled)
        if enabled:
            await update.message.reply_text(
                "🔔 اعلان کارهای جدید روشن شد! هر کار جدیدی (چپتر ۱) بیاد خودم خبرت می‌کنم.",
                reply_markup=MAIN_MENU,
            )
        else:
            await update.message.reply_text(
                "🔕 اعلان کارهای جدید خاموش شد. البته چپتر جدید کارهایی که فالو کردی همچنان برات میاد.",
                reply_markup=MAIN_MENU,
            )

    async def _run_manual_check(self, chat_id: int, send_fn) -> None:
        try:
            report = await self.engine.check()
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("بررسی دستی شکست خورد")
            await send_fn(f"❌ موقع بررسی خطا پیش اومد: {exc}")
            return
        await self._deliver(report)
        mine = sum(1 for item in report.notifications if item.chat_id == chat_id)
        if mine:
            summary = [
                f"✅ چک تموم شد! <b>{fa(mine)}</b> خبر تازه برات فرستادم.",
                f"({fa(report.series_checked)} منبع/کار بررسی شد)",
            ]
        else:
            summary = [
                f"✅ همه {fa(report.series_checked)} منبع و کارهات رو چک کردم؛ فعلاً خبر تازه‌ای نبود 👍",
                f"نگران نباش، خودم {format_interval_fa(self.settings.interval_minutes)} دوباره چک می‌کنم.",
            ]
        for error in report.errors[:3]:
            summary.append(f"⚠️ {esc(error)}")
        await send_fn("\n".join(summary))

    async def cmd_check(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        status_msg = await update.message.reply_text("دارم همه سایت‌ها و کارهات رو چک می‌کنم، یه لحظه… 🔎")
        await self._run_manual_check(
            update.effective_chat.id,
            lambda txt: status_msg.edit_text(txt, parse_mode=ParseMode.HTML),
        )

    # text buttons & direct link pasting ------------------------------------

    async def on_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.message.text:
            return
        text = update.message.text.strip()

        if text == BTN_LIST:
            await self.cmd_list(update, context)
            return
        if text == BTN_NEW:
            await self.cmd_new(update, context)
            return
        if text == BTN_ADD:
            await update.message.reply_text(
                "➕ <b>اضافه کردن کار به لیستت</b>\n"
                "━━━━━━━━━━━━━━\n"
                "خیلی راحته! فقط لینک صفحه مانهوا رو همینجا بفرست.\n"
                "حتی اگه ۱۰ تا لینک داری، همه‌شون رو تو یه پیام (خط به خط) بفرست تا یک‌جا برات فالو کنم 👍",
                parse_mode=ParseMode.HTML,
                reply_markup=MAIN_MENU,
            )
            return
        if text == BTN_CHECK:
            await self.cmd_check(update, context)
            return
        if text == BTN_SITES:
            await self.cmd_sites(update, context)
            return
        if text == BTN_SETTINGS:
            await self.cmd_settings(update, context)
            return

        urls = URL_RE.findall(text)
        if urls:
            chat_id = update.effective_chat.id
            unique_urls = list(dict.fromkeys(urls))
            wait_msg = await update.message.reply_text(
                f"دارم {fa(len(unique_urls))} لینک رو بررسی و اضافه می‌کنم… ⏳"
                if len(unique_urls) > 1
                else "یه لحظه، دارم این لینک رو چک می‌کنم… ⏳"
            )
            results: list[str] = []
            buttons: list[list[InlineKeyboardButton]] = []
            for url in unique_urls:
                _, msg, extra_btns = await self._follow_url_with_fallback(chat_id, url)
                results.append(msg)
                buttons.extend(extra_btns)
            await wait_msg.edit_text(
                "\n\n".join(results)[:4000],
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup(buttons[:8]) if buttons else None,
            )
            return

        await update.message.reply_text(
            "متوجه نشدم 😅 یا از دکمه‌های پایین استفاده کن، یا اگه می‌خوای کاری رو فالو کنی مستقیم لینکش رو بفرست.",
            reply_markup=MAIN_MENU,
        )

    # inline button callbacks -----------------------------------------------

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.data:
            return
        await query.answer()
        chat_id = query.message.chat_id if query.message else update.effective_chat.id
        data = query.data

        if data in {"feed:on", "feed:off"}:
            self.storage.set_feed(chat_id, data == "feed:on")
            text, markup = self._settings_text_and_markup(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            return

        if data == "do:check":
            await query.edit_message_text("دارم همه سایت‌ها و کارهات رو چک می‌کنم، یه لحظه… 🔎")
            await self._run_manual_check(
                chat_id,
                lambda txt: query.edit_message_text(txt, parse_mode=ParseMode.HTML),
            )
            return

        if data.startswith("flw:"):
            token = data[4:]
            series_key = self._action_keys.get(token)
            if not series_key:
                await query.message.reply_text("این دکمه قدیمی شده؛ لینک کار رو دوباره بفرست تا فالوش کنم.")
                return
            info = self.storage.series_info(series_key) or {}
            added = self.storage.add_follow(chat_id, series_key)
            title = info.get("title") or series_key
            if added:
                await query.message.reply_text(
                    f"✅ «<b>{esc(title)}</b>» فالو شد! چپترهای بعدیش بیاد خبرت می‌کنم.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=MAIN_MENU,
                )
            else:
                await query.message.reply_text(f"ℹ️ «{title}» از قبل تو لیستت هست.")
            return

        if data.startswith("sf:"):
            token = data[3:]
            payload = self.storage.get_action(token)
            if not payload:
                await query.message.reply_text("این پیشنهاد قدیمی شده؛ لینک رو دوباره بفرست.")
                return
            wait_msg = await query.message.reply_text("یه لحظه، دارم اضافه‌ش می‌کنم… ⏳")
            _, reply = await self._follow_single(
                chat_id, payload.get("source", ""), payload.get("url", "")
            )
            await wait_msg.edit_text(reply, parse_mode=ParseMode.HTML)
            return

        if data.startswith("dl:"):
            token = data[3:]
            target = self.storage.get_download(token)
            if not target:
                await query.message.reply_text("اطلاعات دانلود این چپتر دیگه موجود نیست.")
                return
            lock_key = (chat_id, token)
            if lock_key in self._active_downloads:
                await query.message.reply_text("این چپتر همین الان در حال دانلوده، یه لحظه صبر کن ⏳")
                return
            self._active_downloads.add(lock_key)
            source_name = target.get("source", "")
            chapter_url = target.get("url", "")
            series_title = target.get("title", "chapter")
            chapter_label = target.get("label", "?")
            source = self.sources.get(source_name)
            if isinstance(source, CssSiteSource):
                base_url = source.config.base_url
            elif source_name == "auto" and chapter_url:
                parsed_ch = urlparse(chapter_url)
                base_url = f"{parsed_ch.scheme}://{parsed_ch.netloc}" if parsed_ch.netloc else ""
            else:
                base_url = ""
            status_msg = await query.message.reply_text(
                f"⏳ دارم «<b>{esc(series_title)}</b>» چپتر {esc(fa(chapter_label))} رو دانلود و زیپ می‌کنم…",
                parse_mode=ParseMode.HTML,
            )
            temp_dir = None
            try:
                temp_dir, parts, page_count = await download_chapter_zip(
                    self.fetcher,
                    source_name,
                    chapter_url,
                    series_title,
                    chapter_label,
                    base_url=base_url,
                )
                total_parts = len(parts)
                for idx, (filename, zip_path) in enumerate(parts, start=1):
                    part_txt = f" (بخش {fa(idx)}/{fa(total_parts)})" if total_parts > 1 else ""
                    caption = (
                        f"📦 <b>{esc(series_title)}</b> — چپتر {esc(fa(chapter_label))}{part_txt}\n"
                        f"🖼 {fa(page_count)} صفحه"
                    )
                    with zip_path.open("rb") as fh:
                        await query.message.reply_document(
                            document=fh,
                            filename=filename,
                            caption=caption,
                            parse_mode=ParseMode.HTML,
                            read_timeout=120,
                            write_timeout=120,
                        )
                await status_msg.delete()
            except DownloadError as exc:
                await status_msg.edit_text(f"❌ {esc(str(exc))}", parse_mode=ParseMode.HTML)
            except Exception as exc:  # pragma: no cover - network dependent
                logger.exception("دانلود زیپ ناموفق بود")
                await status_msg.edit_text(
                    f"❌ موقع دانلود/ارسال زیپ خطا پیش اومد: {esc(str(exc))}",
                    parse_mode=ParseMode.HTML,
                )
            finally:
                self._active_downloads.discard(lock_key)
                if temp_dir is not None:
                    shutil.rmtree(temp_dir, ignore_errors=True)
            return

        if data.startswith("unf:"):
            token = data[4:]
            series_key = self._action_keys.get(token)
            if series_key and self.storage.remove_follow(chat_id, series_key):
                text, markup = self._build_list_message(chat_id)
                await query.edit_message_text(
                    text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
            else:
                await query.message.reply_text("این مورد قبلاً حذف شده یا پیدا نشد.")

    # run -------------------------------------------------------------------

    def run(self) -> None:
        self.application.run_polling(allowed_updates=Update.ALL_TYPES)


def main() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    ManhwaBot(settings).run()


if __name__ == "__main__":
    main()
