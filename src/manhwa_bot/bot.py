"""Telegram bot: /follow, /list, /latest, /check, /feed."""

from __future__ import annotations

import html
import logging
import re

from telegram import BotCommand, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

from manhwa_bot.config import Settings, load_settings
from manhwa_bot.engine import ChatNotification, CheckReport, UpdateEngine
from manhwa_bot.http import Fetcher, FetchError
from manhwa_bot.models import Chapter, Series
from manhwa_bot.sources import build_sources
from manhwa_bot.storage import StateStore

logger = logging.getLogger(__name__)

PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
MANGADEX_URL_RE = re.compile(r"mangadex\.org/(?:title|chapter)/([0-9a-f-]{36})", re.IGNORECASE)

HELP_TEXT = (
    "سلام! من چپترهای جدید مانهوا را برایت پیدا می‌کنم.\n\n"
    "<b>دستورها</b>\n"
    "/latest [منبع] – تازه‌ترین چپترها (مثلاً /latest mangadex)\n"
    "/follow &lt;منبع&gt; &lt;لینک یا شناسه&gt; – دنبال کردن یک سری\n"
    "/unfollow &lt;شماره یا شناسه&gt; – حذف از دنبال‌شده‌ها\n"
    "/list – سری‌هایی که دنبال می‌کنی\n"
    "/feed on | off – فید کلی همه چپترهای جدید\n"
    "/sites – منابع فعال\n"
    "/check – بررسی فوری\n"
    "/help – همین راهنما"
)


def fa(value: str | int) -> str:
    return str(value).translate(PERSIAN_DIGITS)


def esc(value: str | None) -> str:
    return html.escape(value or "", quote=False)


def chapter_message(
    chapter: Chapter, series_url: str = "", *, is_new_series: bool = False
) -> str:
    prefix = "🆕 کار جدید: " if is_new_series else "📖 "
    heading = f"{prefix}<b>{esc(chapter.series_title)}</b>"
    label = chapter.chapter_label or "?"
    lines = [heading, f"چپتر {esc(fa(label))} منتشر شد"]
    extra_title = chapter.title.strip()
    if (
        extra_title
        and len(extra_title) > 2
        and not extra_title.lower().startswith("chapter")
        and extra_title.lower() != chapter.series_title.lower()
    ):
        lines.append(f"عنوان: {esc(extra_title)}")
    lines.append(f'🔗 <a href="{html.escape(chapter.url, quote=True)}">خواندن چپتر</a>')
    if series_url:
        lines.append(f'<a href="{html.escape(series_url, quote=True)}">صفحه سری</a>')
    return "\n".join(lines)


def notification_message(notification: ChatNotification) -> str:
    if len(notification.chapters) == 1:
        return chapter_message(
            notification.chapters[0],
            notification.series_url,
            is_new_series=notification.is_new_series,
        )
    prefix = "🆕 کار جدید: " if notification.is_new_series else "📚 "
    lines = [
        f"{prefix}<b>{esc(notification.series_title)}</b> — "
        f"{fa(len(notification.chapters))} چپتر جدید"
    ]
    for chapter in notification.chapters:
        label = esc(fa(chapter.chapter_label or "?"))
        lines.append(
            f'• چپتر {label} — <a href="{html.escape(chapter.url, quote=True)}">خواندن</a>'
        )
    if notification.series_url:
        lines.append(f'<a href="{html.escape(notification.series_url, quote=True)}">صفحه سری</a>')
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
        self.engine = UpdateEngine(self.storage, self.sources, settings)
        self.application = Application.builder().token(settings.bot_token).build()
        self._register()

    # setup -----------------------------------------------------------------

    def _register(self) -> None:
        handlers = {
            "start": self.cmd_start,
            "help": self.cmd_start,
            "latest": self.cmd_latest,
            "follow": self.cmd_follow,
            "unfollow": self.cmd_unfollow,
            "list": self.cmd_list,
            "feed": self.cmd_feed,
            "sites": self.cmd_sites,
            "check": self.cmd_check,
        }
        for name, callback in handlers.items():
            self.application.add_handler(CommandHandler(name, callback))

    async def post_init(self, application: Application) -> None:
        await application.bot.set_my_commands(
            [
                BotCommand("latest", "تازه‌ترین چپترها"),
                BotCommand("follow", "دنبال کردن یک سری"),
                BotCommand("unfollow", "حذف سری از دنبال‌شده‌ها"),
                BotCommand("list", "لیست دنبال‌شده‌ها"),
                BotCommand("feed", "فید کلی: on / off"),
                BotCommand("sites", "منابع فعال"),
                BotCommand("check", "بررسی فوری"),
                BotCommand("help", "راهنما"),
            ]
        )
        interval = self.settings.interval_minutes * 60
        application.job_queue.run_repeating(
            self._scheduled_check, interval=interval, first=30, name="chapter-check"
        )
        logger.info("بررسی خودکار هر %s دقیقه اجرا می‌شود", self.settings.interval_minutes)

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
                )
            except Exception as exc:  # pragma: no cover - network dependent
                logger.warning("ارسال به %s ناموفق بود: %s", notification.chat_id, exc)

    # commands --------------------------------------------------------------

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat:
            self.storage.chat(update.effective_chat.id)
        available = "، ".join(sorted(self.sources)) or "هیچ"
        await update.message.reply_text(
            f"{HELP_TEXT}\n\nمنابع فعال: {esc(available)}", parse_mode=ParseMode.HTML
        )

    async def cmd_sites(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self.sources:
            await update.message.reply_text("هیچ منبعی فعال نیست؛ sites.json را بررسی کنید.")
            return
        lines = ["<b>منابع فعال</b>"]
        for name in sorted(self.sources):
            lines.append(f"• <code>{esc(name)}</code>")
        lines.append("\nمثال: /follow mangadex https://mangadex.org/title/<شناسه>")
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

    async def cmd_latest(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        name = (context.args[0].strip().lower() if context.args else "") or None
        sources = [name] if name else list(self.settings.feed_sources)
        messages: list[str] = []
        for source_name in sources:
            source = self.sources.get(source_name)
            if source is None:
                messages.append(f"منبع «{esc(source_name)}» فعال نیست. /sites")
                continue
            try:
                chapters = await source.latest_chapters()
            except (FetchError, ValueError) as exc:
                messages.append(f"دریافت از {esc(source_name)} ناموفق بود: {esc(str(exc))}")
                continue
            if not chapters:
                messages.append(f"{esc(source_name)}: چپتری پیدا نشد.")
                continue
            lines = [f"<b>تازه‌ترین {esc(source_name)}</b>"]
            for chapter in chapters[:10]:
                label = esc(fa(chapter.chapter_label or "?"))
                link = html.escape(chapter.url, quote=True)
                lines.append(
                    f'• <a href="{link}">{esc(chapter.series_title)}</a> — چپتر {label}'
                )
            messages.append("\n".join(lines))
        if not messages:
            await update.message.reply_text("هیچ منبعی برای بررسی تنظیم نشده است. /sites را ببینید.")
            return
        await update.message.reply_text(
            "\n\n".join(messages), parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )

    async def cmd_follow(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        parsed = parse_follow_args(context.args or [])
        if parsed is None:
            await update.message.reply_text(
                "شکل درست: /follow mangadex https://mangadex.org/title/…\n"
                "یا: /follow asura https://asurascans.com/comics/…",
            )
            return
        source_name, reference = parsed
        source = self.sources.get(source_name)
        if source is None:
            await update.message.reply_text(
                f"منبع «{source_name}» شناخته نشد. /sites را ببینید."
            )
            return
        try:
            series = await source.resolve_series(series_reference(reference))
            chapters = await source.series_chapters(series.series_id)
        except (FetchError, ValueError) as exc:
            await update.message.reply_text(f"پیدا نشد: {exc}")
            return
        if not series.title and chapters:
            series = Series(series.source, series.series_id, chapters[0].series_title, series.url)

        key = series.key
        added = self.storage.add_follow(chat_id, key)
        self.storage.remember_series(key, series.title, series.url, source_name)
        if chapters:
            self.storage.mark_seen(key, chapters)

        if not added:
            await update.message.reply_text(f"«{series.title}» از قبل در لیست توست.")
            return
        latest = (
            f"\nآخرین چپتر: {esc(fa(chapters[0].chapter_label or '?'))}"
            if chapters
            else "\nهنوز چپتری منتشر نشده."
        )
        await update.message.reply_text(
            f"✅ «<b>{esc(series.title)}</b>» دنبال می‌شود.{latest}\n"
            f"شناسه: <code>{esc(key)}</code>\n"
            "از این به بعد چپترهای تازه را برایت می‌فرستم.",
            parse_mode=ParseMode.HTML,
        )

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
                "شماره سری را از /list بگیر و بفرست: /unfollow 2"
            )
            return
        token = " ".join(context.args).strip()
        if token in {"all", "همه"}:
            for key in list(self.storage.follows(chat_id)):
                self.storage.remove_follow(chat_id, key)
            await update.message.reply_text("همه سری‌ها از لیستت حذف شدند.")
            return
        key = self._resolve_follow_key(chat_id, token)
        if key is None or not self.storage.remove_follow(chat_id, key):
            await update.message.reply_text("پیدا نشد. /list را ببین.")
            return
        info = self.storage.series_info(key) or {}
        await update.message.reply_text(
            f"حذف شد: {info.get('title') or key}"
        )

    async def cmd_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        follows = self.storage.follows(chat_id)
        chat = self.storage.chat(chat_id)
        feed_state = "روشن" if chat.get("feed") else "خاموش"
        if not follows:
            await update.message.reply_text(
                f"لیستت خالی است. فید کلی: {feed_state}\nمثال: /follow mangadex <لینک سری>"
            )
            return
        lines = [f"<b>دنبال‌شده‌ها</b> (فید کلی: {feed_state})"]
        for index, key in enumerate(follows, start=1):
            info = self.storage.series_info(key) or {}
            title = esc(info.get("title") or key)
            url = info.get("url") or ""
            name = f'<a href="{html.escape(url, quote=True)}">{title}</a>' if url else title
            last = info.get("last") or ""
            suffix = f" — چپتر {esc(fa(last))}" if last else ""
            lines.append(f"{fa(index)}. {name}{suffix}")
        lines.append("\nحذف: /unfollow <شماره>")
        await update.message.reply_text(
            "\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )

    async def cmd_feed(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        wants = (context.args[0].strip().lower() if context.args else "")
        if wants not in {"on", "off"}:
            current = self.storage.chat(chat_id).get("feed")
            await update.message.reply_text(
                f"فید کلی الان {'روشن' if current else 'خاموش'} است.\n"
                "روشن کردن: /feed on\nخاموش کردن: /feed off"
            )
            return
        enabled = wants == "on"
        self.storage.set_feed(chat_id, enabled)
        if enabled:
            await update.message.reply_text(
                "فید کلی روشن شد؛ همه چپترهای تازه منابع را می‌فرستم. "
                "برای اینکه از الان شروع شود یک بار /check بزن."
            )
        else:
            await update.message.reply_text("فید کلی خاموش شد. سری‌های دنبال‌شده همچنان می‌آیند.")

    async def cmd_check(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text("در حال بررسی منابع…")
        try:
            report = await self.engine.check()
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("بررسی دستی شکست خورد")
            await update.message.reply_text(f"بررسی ناموفق بود: {exc}")
            return
        await self._deliver(report)
        chat_id = update.effective_chat.id
        mine = sum(1 for item in report.notifications if item.chat_id == chat_id)
        summary = [
            f"بررسی تمام شد: {fa(report.series_checked)} منبع/سری بررسی شد.",
            f"اعلان تازه برای تو: {fa(mine)}",
        ]
        for error in report.errors[:3]:
            summary.append(f"⚠️ {esc(error)}")
        await update.message.reply_text("\n".join(summary), parse_mode=ParseMode.HTML)

    # run -------------------------------------------------------------------

    def run(self) -> None:
        self.application.post_init = self.post_init
        self.application.post_shutdown = self.post_shutdown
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
