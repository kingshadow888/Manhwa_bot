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
    looks_like_new_candidate,
    split_series_key,
)
from manhwa_bot.http import Fetcher, FetchError
from manhwa_bot.models import Chapter, Series
from manhwa_bot.search import (
    SearchResult,
    extract_chapter_number_from_url,
    extract_title_query_from_url,
    find_chapter_matches,
    search_alternatives,
)
from manhwa_bot.sources import CssSiteSource, GenericSiteSource, Source, build_sources
from manhwa_bot.sources.generic import CHAPTER_PATH_RE
from manhwa_bot.storage import StateStore

logger = logging.getLogger(__name__)

_KNOWN_BLOCKED_HOSTS = frozenset({"comix.to", "comix.li", "comix.ws"})

PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
MANGADEX_URL_RE = re.compile(r"mangadex\.org/(?:title|chapter)/([0-9a-f-]{36})", re.IGNORECASE)
MANGADEX_CHAPTER_URL_RE = re.compile(r"mangadex\.org/chapter/([0-9a-f-]{36})", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

COOL_LINE = "──────────────────────"

BTN_LIST = "📚 کارهای من"
BTN_NEW = "❄️ کارهای جدید"
BTN_DL_LATEST = "⬇️ دانلود آخرین چپتر"
BTN_ADD = "➕ افزودن کار"
BTN_CHECK = "🔍 چک فوری"
BTN_SITES = "🌐 سایت‌ها"
BTN_SETTINGS = "⚙️ تنظیمات"

MAIN_MENU = ReplyKeyboardMarkup(
    [
        [BTN_LIST, BTN_NEW],
        [BTN_DL_LATEST, BTN_ADD],
        [BTN_CHECK, BTN_SITES],
        [BTN_SETTINGS],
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
    prefix = "💠 کار جدید · " if is_new_series else "❄️ "
    display_title = series_title_override or chapter.series_title
    heading = f"{prefix}<b>{esc(display_title)}</b>"
    label = chapter.chapter_label or "?"
    lines = [
        heading,
        COOL_LINE,
        f"🔹 منبع: <code>{esc(chapter.source)}</code>",
        f"🧊 چپتر <b>{esc(fa(label))}</b> منتشر شد",
    ]
    extra_title = chapter.title.strip()
    if (
        extra_title
        and len(extra_title) > 2
        and not extra_title.lower().startswith("chapter")
        and extra_title.lower() != display_title.lower()
    ):
        lines.append(f"▫️ عنوان: {esc(extra_title)}")
    lines.append(f'🌊 <a href="{html.escape(chapter.url, quote=True)}">خواندن چپتر</a>')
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
    prefix = "💠 کار جدید · " if notification.is_new_series else "🧊 "
    source_name = notification.chapters[0].source if notification.chapters else ""
    lines = [
        f"{prefix}<b>{esc(notification.series_title)}</b>",
        f"▫️ {fa(len(notification.chapters))} چپتر جدید",
        COOL_LINE,
    ]
    if source_name:
        lines.append(f"🔹 منبع: <code>{esc(source_name)}</code>")
    for chapter in notification.chapters:
        label = esc(fa(chapter.chapter_label or "?"))
        lines.append(
            f'◦ چپتر {label} — <a href="{html.escape(chapter.url, quote=True)}">خواندن</a>'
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
        self._awaiting_download: set[int] = set()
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

    # UI builders (cool frosty glass theme) ---------------------------------

    def _main_inline_markup(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("📚 کارهای من", callback_data="nav:list"),
                    InlineKeyboardButton("❄️ کارهای جدید", callback_data="nav:new"),
                ],
                [
                    InlineKeyboardButton("⬇️ دانلود آخرین چپتر", callback_data="nav:dl"),
                    InlineKeyboardButton("➕ افزودن کار", callback_data="nav:add"),
                ],
                [
                    InlineKeyboardButton("🔍 چک فوری", callback_data="do:check"),
                    InlineKeyboardButton("🌐 سایت‌ها", callback_data="nav:sites"),
                ],
                [InlineKeyboardButton("⚙️ وضعیت و تنظیمات", callback_data="nav:settings")],
            ]
        )

    def _back_markup(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("‹ بازگشت به منوی اصلی", callback_data="nav:home")]]
        )

    def _start_text(self, chat_id: int) -> str:
        chat = self.storage.chat(chat_id)
        feed_state = "💠 روشن" if chat.get("feed") else "▫️ خاموش"
        interval_txt = format_interval_fa(
            self.settings.interval_minutes, self.settings.check_align_hour
        )
        active_count = sum(1 for name in self.sources if name != "auto")
        follows_count = len(chat.get("follows", []))
        return (
            "❄️ <b>ManhwaChecker</b>\n"
            f"{COOL_LINE}\n"
            "همه‌چیز آماده است؛ لازم نیست خودت مدام سایت‌ها رو چک کنی.\n\n"
            f"🔹 بررسی خودکار: <b>{interval_txt}</b>\n"
            f"🔹 اعلان کارهای جدید: <b>{feed_state}</b>\n"
            f"🔹 کارهای فالوشده: <b>{fa(follows_count)}</b>\n"
            f"🔹 منابع فعال: <b>{fa(active_count)} سایت</b> + شناسایی خودکار\n"
            f"{COOL_LINE}\n"
            "• برای <b>فالو کردن</b>، لینک مانهوا رو همینجا بفرست.\n"
            "• برای <b>دانلود مستقیم آخرین چپتر</b>، دکمه زیر رو بزن."
        )

    def _add_text(self) -> str:
        return (
            "➕ <b>افزودن کار به لیست</b>\n"
            f"{COOL_LINE}\n"
            "فقط لینک صفحه مانهوا رو همینجا بفرست.\n"
            "• حتی می‌تونی چندتا لینک رو خط‌به‌خط توی یه پیام بفرستی.\n"
            "• سایت‌های جدید هم خودکار شناسایی می‌شن.\n"
            "• اگه سایتی مسدود باشه، معادلش رو تو منابع مانهوا/مانها پیدا می‌کنم."
        )

    def _dl_prompt_text_and_markup(self) -> tuple[str, InlineKeyboardMarkup]:
        text = (
            "⬇️ <b>دانلود آخرین چپتر (فایل زیپ)</b>\n"
            f"{COOL_LINE}\n"
            "لینک صفحه مانهوا، لینک چپتر، یا حتی لینک <code>comix</code> رو همینجا بفرست:\n\n"
            "🔹 لینک صفحه سری ← <b>آخرین چپتر</b> رو پیدا و زیپ می‌کنم\n"
            "🔹 لینک مستقیم چپتر ← <b>همون چپتر</b> رو زیپ می‌کنم\n"
            "🔹 لینک <code>comix</code> ← همون چپتر رو از منابع باز پیدا و زیپ می‌کنم\n\n"
            "<i>منتظر لینکت هستم…</i>"
        )
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("✖️ انصراف", callback_data="nav:cancel")]]
        )
        return text, markup

    def _sites_text_and_markup(self) -> tuple[str, InlineKeyboardMarkup]:
        if not self.sources:
            return "فعلاً هیچ سایتی فعال نیست؛ فایل sites.json رو چک کن.", self._back_markup()
        lines = ["🌐 <b>منابع فعال</b>", COOL_LINE]
        for name in sorted(self.sources):
            if name == "auto":
                continue
            source = self.sources[name]
            if isinstance(source, CssSiteSource):
                url = source.config.base_url
                lines.append(
                    f'🔹 <code>{esc(name)}</code> · <a href="{html.escape(url, quote=True)}">{esc(_host(url))}</a>'
                )
            else:
                lines.append(
                    '🔹 <code>mangadex</code> · <a href="https://mangadex.org">mangadex.org</a>'
                )
        lines.append(
            f"\n{COOL_LINE}\n"
            "▫️ سایت‌های خارج از لیست هم خودکار شناسایی می‌شن."
        )
        return "\n".join(lines), self._back_markup()

    def _notification_markup(self, notification: ChatNotification) -> InlineKeyboardMarkup | None:
        rows: list[list[InlineKeyboardButton]] = []
        link_row: list[InlineKeyboardButton] = []
        if len(notification.chapters) == 1 and notification.chapters[0].url:
            link_row.append(
                InlineKeyboardButton("🌊 خوندن چپتر", url=notification.chapters[0].url)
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
        feed_badge = "💠 روشن" if feed_on else "▫️ خاموش"
        mode_txt = "فقط کارهای جدید (چپتر ۱)" if self.settings.feed_new_series_only else "همه چپترهای جدید"
        active_count = sum(1 for name in self.sources if name != "auto")
        text = (
            "⚙️ <b>وضعیت و تنظیمات</b>\n"
            f"{COOL_LINE}\n"
            f"🔹 بررسی خودکار: <b>{interval_txt}</b>\n"
            f"🔹 اعلان کارهای جدید: <b>{feed_badge}</b>\n"
            f"🔹 حالت فید: {mode_txt}\n"
            f"🔹 کارهای فالوشده: <b>{fa(follows_count)}</b>\n"
            f"🔹 منابع فعال: <b>{fa(active_count)}</b> (+ شناسایی خودکار)\n"
            f"{COOL_LINE}\n"
            "همه سایت‌ها سر وقت به‌صورت خودکار بررسی می‌شن."
        )
        toggle_label = (
            "🔕 خاموش کردن اعلان کارهای جدید" if feed_on else "💠 روشن کردن اعلان کارهای جدید"
        )
        toggle_data = "feed:off" if feed_on else "feed:on"
        markup = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(toggle_label, callback_data=toggle_data)],
                [InlineKeyboardButton("🔍 همین الان چک کن", callback_data="do:check")],
                [InlineKeyboardButton("‹ بازگشت به منوی اصلی", callback_data="nav:home")],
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
            "dl": self.cmd_dl,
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
                BotCommand("dl", "دانلود آخرین چپتر با لینک"),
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

    # download latest chapter helpers ---------------------------------------

    def _source_base_url(self, source_name: str, chapter_url: str) -> str:
        source = self.sources.get(source_name)
        if isinstance(source, CssSiteSource):
            return source.config.base_url
        if source_name == "auto" and chapter_url:
            parsed_ch = urlparse(chapter_url)
            return f"{parsed_ch.scheme}://{parsed_ch.netloc}" if parsed_ch.netloc else ""
        return ""

    def _is_direct_chapter_url(self, url: str, source_name: str) -> bool:
        if source_name == "mangadex":
            return bool(MANGADEX_CHAPTER_URL_RE.search(url))
        source = self.sources.get(source_name)
        if isinstance(source, CssSiteSource) and source.config.chapter_url_regex:
            if re.search(source.config.chapter_url_regex, url):
                return True
        return bool(CHAPTER_PATH_RE.search(urlparse(url).path))

    async def _resolve_download_target_from_url(
        self, url: str
    ) -> tuple[str, str, str, str]:
        """Resolve a series or direct chapter URL to (source, chapter_url, title, label)."""
        detected = detect_source_from_url(url, self.sources)
        if not detected:
            host = _host(url)
            if any(host == b or host.endswith("." + b) for b in _KNOWN_BLOCKED_HOSTS):
                raise DownloadError(
                    f"سایت <code>{esc(host)}</code> پشت Cloudflare است و مستقیم قابل دانلود نیست."
                )
            source_name = "auto"
        else:
            source_name = detected

        source = self.sources[source_name]
        if self._is_direct_chapter_url(url, source_name):
            title = extract_title_query_from_url(url).title() or "chapter"
            label = "?"
            if isinstance(source, CssSiteSource) and source.config.chapter_url_regex:
                m = re.search(source.config.chapter_url_regex, url)
                if m:
                    gd = m.groupdict()
                    slug = gd.get("slug") or gd.get("series") or ""
                    if slug:
                        title = slug.replace("-", " ").title()
                    raw_ch = gd.get("chapter") or ""
                    ch_num = re.search(r"([0-9]+(?:\.[0-9]+)?)", raw_ch)
                    label = ch_num.group(1) if ch_num else (raw_ch or "?")
            else:
                m = CHAPTER_PATH_RE.search(urlparse(url).path)
                if m:
                    label = m.group(1)
            return source_name, url, title, label

        try:
            series = await source.resolve_series(series_reference(url))
            chapters = await source.series_chapters(series.series_id)
        except (FetchError, ValueError) as exc:
            raise DownloadError(f"نتونستم اطلاعات سری رو بگیرم: {esc(str(exc))}") from exc
        if not chapters:
            raise DownloadError("هیچ چپتری روی صفحه این کار پیدا نشد.")
        latest = chapters[0]
        title = series.title or latest.series_title or "chapter"
        return source_name, latest.url, title, (latest.chapter_label or "?")

    async def _send_chapter_zip(
        self,
        message,
        chat_id: int,
        source_name: str,
        chapter_url: str,
        series_title: str,
        chapter_label: str,
        *,
        status_msg=None,
    ) -> None:
        lock_key = (chat_id, _key_token(f"{source_name}:{chapter_url}"))
        if lock_key in self._active_downloads:
            reply_txt = "⏳ این چپتر همین الان در حال دانلوده، یه لحظه صبر کن."
            if status_msg:
                await status_msg.edit_text(reply_txt)
            else:
                await message.reply_text(reply_txt)
            return
        self._active_downloads.add(lock_key)
        base_url = self._source_base_url(source_name, chapter_url)
        progress_txt = (
            f"❄️ دارم «<b>{esc(series_title)}</b>» چپتر <b>{esc(fa(chapter_label))}</b> "
            "رو دانلود و زیپ می‌کنم…"
        )
        if status_msg is None:
            status_msg = await message.reply_text(progress_txt, parse_mode=ParseMode.HTML)
        else:
            await status_msg.edit_text(progress_txt, parse_mode=ParseMode.HTML)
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
                    f"🧊 <b>{esc(series_title)}</b> — چپتر {esc(fa(chapter_label))}{part_txt}\n"
                    f"🔹 {fa(page_count)} صفحه · <code>{esc(source_name)}</code>"
                )
                with zip_path.open("rb") as fh:
                    await message.reply_document(
                        document=fh,
                        filename=filename,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        read_timeout=120,
                        write_timeout=120,
                    )
            await status_msg.delete()
        except DownloadError as exc:
            await status_msg.edit_text(
                f"▫️ {esc(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=self._back_markup(),
            )
        except Exception as exc:  # pragma: no cover - network dependent
            logger.exception("دانلود زیپ ناموفق بود")
            await status_msg.edit_text(
                f"▫️ موقع دانلود/ارسال زیپ خطا پیش اومد: {esc(str(exc))}",
                parse_mode=ParseMode.HTML,
                reply_markup=self._back_markup(),
            )
        finally:
            self._active_downloads.discard(lock_key)
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)

    async def _handle_download_latest_url(self, message, chat_id: int, url: str) -> None:
        status_msg = await message.reply_text(
            "🔎 دارم آخرین چپتر این لینک رو پیدا می‌کنم…",
            parse_mode=ParseMode.HTML,
        )
        try:
            source_name, ch_url, title, label = await self._resolve_download_target_from_url(url)
        except DownloadError as exc:
            query = extract_title_query_from_url(url)
            target_ch = extract_chapter_number_from_url(url)
            if query:
                ch_hint = f" (چپتر {fa(target_ch)})" if target_ch else ""
                await status_msg.edit_text(
                    f"▫️ {str(exc)}\n\n"
                    f"🔎 دارم «<b>{esc(query)}</b>»{ch_hint} رو تو منابع باز مانهوا/مانها می‌گردم…",
                    parse_mode=ParseMode.HTML,
                )
                enabled = {n for n in self.sources if n != "auto"}
                matches = await find_chapter_matches(
                    self.fetcher,
                    self.sources,
                    query,
                    target_chapter=target_ch,
                    enabled_sources=enabled,
                )
                if matches:
                    heading = (
                        f"🧊 برای «<b>{esc(query)}</b>»{ch_hint} این گزینه‌ها رو پیدا کردم:"
                    )
                    lines = [f"▫️ {str(exc)}", "", heading, COOL_LINE]
                    rows: list[list[InlineKeyboardButton]] = []
                    for idx, match in enumerate(matches, start=1):
                        lbl_fa = fa(match.chapter_label)
                        link = html.escape(match.series_url, quote=True)
                        lines.append(
                            f"{fa(idx)}. <a href=\"{link}\">{esc(match.series_title)}</a> "
                            f"· چپتر <b>{esc(lbl_fa)}</b> <i>({esc(match.source)})</i>"
                        )
                        tok = _key_token(f"{match.source}:{match.chapter_url}")
                        self.storage.save_download(
                            tok,
                            {
                                "source": match.source,
                                "url": match.chapter_url,
                                "title": match.series_title,
                                "label": match.chapter_label,
                            },
                        )
                        rows.append(
                            [
                                InlineKeyboardButton(
                                    f"📥 زیپ چپتر {lbl_fa} ({match.source})",
                                    callback_data=f"dl:{tok}",
                                )
                            ]
                        )
                    rows.append(
                        [InlineKeyboardButton("‹ بازگشت به منوی اصلی", callback_data="nav:home")]
                    )
                    await status_msg.edit_text(
                        "\n".join(lines)[:4000],
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                        reply_markup=InlineKeyboardMarkup(rows),
                    )
                    return
                await status_msg.edit_text(
                    f"▫️ {str(exc)}\n\n"
                    f"متأسفانه برای «<b>{esc(query)}</b>»{ch_hint} معادلی تو منابع باز پیدا نشد.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=self._back_markup(),
                )
                return
            await status_msg.edit_text(
                f"▫️ {str(exc)}",
                parse_mode=ParseMode.HTML,
                reply_markup=self._back_markup(),
            )
            return
        await self._send_chapter_zip(
            message, chat_id, source_name, ch_url, title, label, status_msg=status_msg
        )

    # commands --------------------------------------------------------------

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        self._awaiting_download.discard(chat_id)
        self.storage.register_chat(chat_id, default_feed=True)
        await update.message.reply_text(
            "❄️ به ربات خوش اومدی",
            reply_markup=MAIN_MENU,
        )
        await update.message.reply_text(
            self._start_text(chat_id),
            parse_mode=ParseMode.HTML,
            reply_markup=self._main_inline_markup(),
        )

    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        self._awaiting_download.discard(chat_id)
        interval_txt = format_interval_fa(
            self.settings.interval_minutes, self.settings.check_align_hour
        )
        text = (
            "❄️ <b>راهنمای سریع</b>\n"
            f"{COOL_LINE}\n"
            f"ربات {interval_txt} خودکار همه سایت‌ها رو چک می‌کنه.\n\n"
            "🔹 <b>افزودن کار:</b> لینک مانهوا رو مستقیم بفرست (تکی یا چندتایی).\n"
            "🔹 <b>دانلود آخرین چپتر:</b> دکمه «⬇️ دانلود آخرین چپتر» یا <code>/dl لینک</code>.\n"
            "🔹 <b>کارهای من:</b> دیدن لیست و حذف با دکمه شیشه‌ای.\n"
            "🔹 <b>کارهای جدید:</b> اسکن لحظه‌ای کارهای تازه (چپتر ۱ تا ۳).\n"
            "🔹 <b>تنظیمات:</b> روشن/خاموش کردن اعلان کارهای جدید و چک فوری.\n"
            "🔹 <code>/latest نام_سایت</code> · آخرین چپترهای یک سایت خاص."
        )
        await update.message.reply_text(
            text, parse_mode=ParseMode.HTML, reply_markup=self._main_inline_markup()
        )

    async def cmd_dl(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        urls = URL_RE.findall(" ".join(context.args or []))
        if urls:
            self._awaiting_download.discard(chat_id)
            await self._handle_download_latest_url(update.message, chat_id, urls[0])
            return
        self._awaiting_download.add(chat_id)
        text, markup = self._dl_prompt_text_and_markup()
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)

    async def cmd_sites(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._awaiting_download.discard(update.effective_chat.id)
        text, markup = self._sites_text_and_markup()
        await update.message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=markup,
        )

    async def cmd_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        self._awaiting_download.discard(chat_id)
        text, markup = self._settings_text_and_markup(chat_id)
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)

    async def _scan_new_works_text(self) -> str:
        max_ch = self.settings.new_series_max_chapter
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
                if looks_like_new_candidate(series_chapters, max_chapter=max_ch):
                    new_works.append(series_chapters[0])
            if new_works:
                lines = [f"🔹 <b>{esc(source_name)}</b>"]
                for ch in new_works[:8]:
                    label = esc(fa(ch.chapter_label or "?"))
                    link = html.escape(ch.url, quote=True)
                    lines.append(f'◦ <a href="{link}">{esc(ch.series_title)}</a> — چپتر {label}')
                found_sections.append("\n".join(lines))

        max_fa = fa(int(max_ch) if max_ch.is_integer() else max_ch)
        if not found_sections:
            return (
                "❄️ <b>کارهای جدید</b>\n"
                f"{COOL_LINE}\n"
                f"الان تو صفحه اول سایت‌ها کار تازه‌ای (تا چپتر {max_fa}) پیدا نکردم.\n"
                "خودم سر وقت خودکار دوباره چک می‌کنم."
            )

        header = f"❄️ <b>کارهای جدید روی سایت‌ها (تا چپتر {max_fa})</b>\n{COOL_LINE}\n\n"
        body = "\n\n".join(found_sections)
        return (header + body)[:4000]

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        self._awaiting_download.discard(update.effective_chat.id)
        status_msg = await update.message.reply_text("❄️ دارم دنبال کارهای جدید می‌گردم…")
        text = await self._scan_new_works_text()
        await status_msg.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=self._back_markup(),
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

    def _build_list_message(self, chat_id: int) -> tuple[str, InlineKeyboardMarkup]:
        follows = self.storage.follows(chat_id)
        chat = self.storage.chat(chat_id)
        feed_state = "💠 روشن" if chat.get("feed") else "▫️ خاموش"
        if not follows:
            text = (
                "📚 <b>لیست کارهای من</b>\n"
                f"{COOL_LINE}\n"
                f"🔹 اعلان کارهای جدید: <b>{feed_state}</b>\n\n"
                "فعلاً لیستت خالیه؛ لینک هر مانهوایی که می‌خونی رو بفرست تا اضافه‌ش کنم."
            )
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("➕ افزودن کار", callback_data="nav:add")],
                    [InlineKeyboardButton("‹ بازگشت به منوی اصلی", callback_data="nav:home")],
                ]
            )
            return text, markup

        lines = [
            f"📚 <b>کارهای من</b> · {fa(len(follows))} کار",
            f"🔹 اعلان کارهای جدید: <b>{feed_state}</b>",
            COOL_LINE,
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
            suffix = f" · چپتر {esc(fa(last))}" if last else ""
            lines.append(f"{fa(index)}. {name}{suffix} <i>({esc(source_name)})</i>")
            if index <= 12:
                tok = self._register_action_key(key)
                row.append(InlineKeyboardButton(f"🗑 {fa(index)}", callback_data=f"unf:{tok}"))
                if len(row) == 4:
                    buttons.append(row)
                    row = []
        if row:
            buttons.append(row)
        if len(follows) > 12:
            lines.append("\n▫️ برای حذف شماره‌های بالاتر بزن: <code>/unfollow شماره</code>")
        buttons.append(
            [
                InlineKeyboardButton("⬇️ دانلود آخرین چپتر", callback_data="nav:dl"),
                InlineKeyboardButton("➕ افزودن کار", callback_data="nav:add"),
            ]
        )
        buttons.append([InlineKeyboardButton("‹ بازگشت به منوی اصلی", callback_data="nav:home")])
        return "\n".join(lines), InlineKeyboardMarkup(buttons)

    async def cmd_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        self._awaiting_download.discard(chat_id)
        text, markup = self._build_list_message(chat_id)
        await update.message.reply_text(
            text,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=markup,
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
        chat_id = update.effective_chat.id
        text = update.message.text.strip()

        if text == BTN_LIST:
            await self.cmd_list(update, context)
            return
        if text == BTN_NEW:
            await self.cmd_new(update, context)
            return
        if text == BTN_DL_LATEST:
            self._awaiting_download.add(chat_id)
            prompt, markup = self._dl_prompt_text_and_markup()
            await update.message.reply_text(prompt, parse_mode=ParseMode.HTML, reply_markup=markup)
            return
        if text == BTN_ADD:
            self._awaiting_download.discard(chat_id)
            await update.message.reply_text(
                self._add_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=self._back_markup(),
            )
            return
        if text == BTN_CHECK:
            self._awaiting_download.discard(chat_id)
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
            unique_urls = list(dict.fromkeys(urls))
            if chat_id in self._awaiting_download:
                self._awaiting_download.discard(chat_id)
                await self._handle_download_latest_url(update.message, chat_id, unique_urls[0])
                return
            wait_msg = await update.message.reply_text(
                f"❄️ دارم {fa(len(unique_urls))} لینک رو بررسی و اضافه می‌کنم…"
                if len(unique_urls) > 1
                else "❄️ یه لحظه، دارم این لینک رو بررسی می‌کنم…"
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
                reply_markup=InlineKeyboardMarkup(buttons[:8]) if buttons else self._back_markup(),
            )
            return

        if chat_id in self._awaiting_download:
            prompt, markup = self._dl_prompt_text_and_markup()
            await update.message.reply_text(
                "▫️ لطفاً یک لینک معتبر بفرست، یا انصراف بزن.\n\n" + prompt,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            return

        await update.message.reply_text(
            "❄️ می‌تونی از دکمه‌های شیشه‌ای پایین استفاده کنی یا مستقیم لینک مانهوا بفرستی.",
            reply_markup=self._main_inline_markup(),
        )

    # inline button callbacks -----------------------------------------------

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.data:
            return
        await query.answer()
        chat_id = query.message.chat_id if query.message else update.effective_chat.id
        data = query.data

        if data in {"nav:home", "nav:cancel"}:
            self._awaiting_download.discard(chat_id)
            await query.edit_message_text(
                self._start_text(chat_id),
                parse_mode=ParseMode.HTML,
                reply_markup=self._main_inline_markup(),
            )
            return

        if data == "nav:list":
            self._awaiting_download.discard(chat_id)
            text, markup = self._build_list_message(chat_id)
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=markup,
            )
            return

        if data == "nav:new":
            self._awaiting_download.discard(chat_id)
            await query.edit_message_text("❄️ دارم دنبال کارهای جدید می‌گردم…")
            text = await self._scan_new_works_text()
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=self._back_markup(),
            )
            return

        if data == "nav:dl":
            self._awaiting_download.add(chat_id)
            text, markup = self._dl_prompt_text_and_markup()
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            return

        if data == "nav:add":
            self._awaiting_download.discard(chat_id)
            await query.edit_message_text(
                self._add_text(),
                parse_mode=ParseMode.HTML,
                reply_markup=self._back_markup(),
            )
            return

        if data == "nav:sites":
            self._awaiting_download.discard(chat_id)
            text, markup = self._sites_text_and_markup()
            await query.edit_message_text(
                text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=markup,
            )
            return

        if data == "nav:settings":
            self._awaiting_download.discard(chat_id)
            text, markup = self._settings_text_and_markup(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            return

        if data in {"feed:on", "feed:off"}:
            self.storage.set_feed(chat_id, data == "feed:on")
            text, markup = self._settings_text_and_markup(chat_id)
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            return

        if data == "do:check":
            self._awaiting_download.discard(chat_id)
            await query.edit_message_text("❄️ دارم همه سایت‌ها و کارهات رو چک می‌کنم…")
            await self._run_manual_check(
                chat_id,
                lambda txt: query.edit_message_text(
                    txt, parse_mode=ParseMode.HTML, reply_markup=self._back_markup()
                ),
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
                    f"💠 «<b>{esc(title)}</b>» فالو شد! چپترهای بعدیش بیاد خبرت می‌کنم.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=self._back_markup(),
                )
            else:
                await query.message.reply_text(f"▫️ «{title}» از قبل تو لیستت هست.")
            return

        if data.startswith("sf:"):
            token = data[3:]
            payload = self.storage.get_action(token)
            if not payload:
                await query.message.reply_text("این پیشنهاد قدیمی شده؛ لینک رو دوباره بفرست.")
                return
            wait_msg = await query.message.reply_text("❄️ یه لحظه، دارم اضافه‌ش می‌کنم…")
            _, reply = await self._follow_single(
                chat_id, payload.get("source", ""), payload.get("url", "")
            )
            await wait_msg.edit_text(
                reply, parse_mode=ParseMode.HTML, reply_markup=self._back_markup()
            )
            return

        if data.startswith("dl:"):
            token = data[3:]
            target = self.storage.get_download(token)
            if not target:
                await query.message.reply_text("اطلاعات دانلود این چپتر دیگه موجود نیست.")
                return
            await self._send_chapter_zip(
                query.message,
                chat_id,
                target.get("source", ""),
                target.get("url", ""),
                target.get("title", "chapter"),
                target.get("label", "?"),
            )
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
