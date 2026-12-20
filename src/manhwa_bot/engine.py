from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from manhwa_bot.config import Settings
from manhwa_bot.models import Chapter
from manhwa_bot.sources.base import Source
from manhwa_bot.storage import StateStore, infer_series_url

logger = logging.getLogger(__name__)

MAX_NOTIFICATIONS_PER_SERIES = 5
_BAD_SERIES_TITLES = frozenset(
    {
        "",
        "whatsapp",
        "facebook",
        "twitter",
        "telegram",
        "pinterest",
        "new",
        "read",
        "latest",
        "info",
        "bookmark",
        "javascript required",
    }
)


def _pick_series_title(primary: str, stored: str, series_id: str) -> str:
    p = (primary or "").strip()
    s = (stored or "").strip()
    if p and p.lower() not in _BAD_SERIES_TITLES:
        return p
    if s and s.lower() not in _BAD_SERIES_TITLES:
        return s
    return p or s or series_id.replace("-", " ").title()


@dataclass
class ChatNotification:
    chat_id: int
    chapters: list[Chapter]
    series_title: str
    series_url: str
    is_new_series: bool = False
    series_key: str = ""


@dataclass
class CheckReport:
    notifications: list[ChatNotification] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    series_checked: int = 0


def split_series_key(series_key: str) -> tuple[str, str]:
    source, _, series_id = series_key.partition(":")
    return source, series_id


def chapter_number(chapter: Chapter) -> float | None:
    label = (chapter.chapter_label or "").strip()
    if not label:
        return None
    try:
        return float(label)
    except ValueError:
        return None


def is_first_chapter(chapter: Chapter) -> bool:
    value = chapter_number(chapter)
    return value is not None and 0.0 <= value <= 1.0


def min_chapter_number(chapters: list[Chapter]) -> float | None:
    nums = [n for ch in chapters if (n := chapter_number(ch)) is not None]
    return min(nums) if nums else None


def max_chapter_number(chapters: list[Chapter]) -> float | None:
    nums = [n for ch in chapters if (n := chapter_number(ch)) is not None]
    return max(nums) if nums else None


def looks_like_new_candidate(chapters: list[Chapter], *, max_chapter: float = 10.0) -> bool:
    """Homepage candidate check: allows mass-releases and cards hiding chapter 1."""
    if not chapters:
        return False
    highest = max_chapter_number(chapters)
    return highest is not None and 0.0 <= highest <= max_chapter


def looks_like_new_work(chapters: list[Chapter], *, max_chapter: float = 10.0) -> bool:
    """Full series-page check: low starting chapter (<= 2) and total chapters <= max_chapter."""
    if not chapters:
        return False
    lowest = min_chapter_number(chapters)
    highest = max_chapter_number(chapters)
    return (
        lowest is not None
        and highest is not None
        and 0.0 <= lowest <= 2.0
        and highest <= max_chapter
    )


class UpdateEngine:
    def __init__(self, storage: StateStore, sources: dict[str, Source], settings: Settings) -> None:
        self.storage = storage
        self.sources = sources
        self.settings = settings

    async def check(self) -> CheckReport:
        report = CheckReport()
        feed_chats = set(self.storage.feed_targets()) if self.settings.feed_enabled else set()
        feed_sources = [name for name in self.settings.feed_sources if name in self.sources]
        followed = self.storage.followed_series()

        feed_targets: dict[str, set[int]] = {}
        follow_targets: dict[str, set[int]] = {}
        batches: dict[str, list[Chapter]] = {}
        initialized_feed_series: set[str] = set()

        for source_name in feed_sources:
            was_initialized = bool(self.storage.feed_seen(source_name))
            try:
                chapters = await self.sources[source_name].latest_chapters()
            except Exception as exc:
                logger.warning("منبع %s خطا داد: %s", source_name, exc)
                report.errors.append(f"{source_name}: {exc}")
                continue
            report.series_checked += 1
            if chapters:
                self.storage.mark_feed_seen(source_name, chapters)
            for chapter in chapters:
                batches.setdefault(chapter.series_key, []).append(chapter)
                if feed_chats:
                    feed_targets.setdefault(chapter.series_key, set()).update(feed_chats)
                if was_initialized:
                    initialized_feed_series.add(chapter.series_key)
            await self._pause()

        for series_key, info in followed.items():
            source_name, series_id = split_series_key(series_key)
            source = self.sources.get(source_name)
            if source is None:
                report.errors.append(f"{source_name}: منبع فعال نیست")
                continue
            try:
                chapters = await source.series_chapters(series_id)
            except Exception as exc:
                logger.warning("سری %s خطا داد: %s", series_key, exc)
                report.errors.append(f"{series_key}: {exc}")
                continue
            report.series_checked += 1
            if not chapters:
                continue
            raw_title = chapters[0].series_title
            title = _pick_series_title(raw_title, info.get("title", ""), series_id)
            self.storage.remember_series(series_key, title, info.get("url", ""), source_name)
            batches[series_key] = chapters
            follow_targets.setdefault(series_key, set()).update(
                int(chat_id) for chat_id in info.get("chats", [])
            )
            await self._pause()

        for series_key, chapters in batches.items():
            if not chapters:
                continue
            was_new_series = self.storage.is_new_series(series_key)
            allow_new = series_key in initialized_feed_series
            new_chapters = self._new_chapters(series_key, chapters, allow_new_series=allow_new)
            self.storage.mark_seen(series_key, chapters)
            if not new_chapters:
                continue

            chat_ids: set[int] = set(follow_targets.get(series_key, set()))
            series_feed_chats = feed_targets.get(series_key, set())
            if series_feed_chats:
                if self.settings.feed_new_series_only:
                    if (
                        was_new_series
                        and looks_like_new_candidate(
                            chapters, max_chapter=self.settings.new_series_max_chapter
                        )
                        and await self._verify_new_work(
                            series_key,
                            already_full=(series_key in followed),
                            homepage_chapters=chapters,
                        )
                    ):
                        chat_ids.update(series_feed_chats)
                else:
                    chat_ids.update(series_feed_chats)

            if not chat_ids:
                continue
            info = self.storage.series_info(series_key) or {}
            _, series_id = split_series_key(series_key)
            series_url = info.get("url") or self._series_url(new_chapters[0])
            series_title = _pick_series_title(
                new_chapters[0].series_title, info.get("title", ""), series_id
            )
            for chat_id in sorted(chat_ids):
                report.notifications.append(
                    ChatNotification(
                        chat_id=chat_id,
                        chapters=new_chapters[:MAX_NOTIFICATIONS_PER_SERIES],
                        series_title=series_title,
                        series_url=series_url,
                        is_new_series=was_new_series,
                        series_key=series_key,
                    )
                )

        return report

    async def _verify_new_work(
        self,
        series_key: str,
        *,
        already_full: bool,
        homepage_chapters: list[Chapter] | None = None,
    ) -> bool:
        if already_full:
            return True
        source_name, series_id = split_series_key(series_key)
        source = self.sources.get(source_name)
        if source is None:
            return True
        try:
            full_chapters = await source.series_chapters(series_id)
        except Exception as exc:
            logger.debug("بررسی تکمیلی کار جدید %s ناموفق بود: %s", series_key, exc)
            # Without the full series page, only accept if chapter 0/1 is visibly present
            return any(is_first_chapter(ch) for ch in (homepage_chapters or []))
        if not full_chapters:
            return any(is_first_chapter(ch) for ch in (homepage_chapters or []))
        highest = max_chapter_number(full_chapters)
        lowest = min_chapter_number(full_chapters)
        if highest is not None and highest > self.settings.new_series_max_chapter:
            logger.info(
                "رد شدن %s به‌عنوان کار جدید (حداکثر چپتر روی صفحه سری: %s)",
                series_key,
                highest,
            )
            self.storage.mark_seen(series_key, full_chapters)
            return False
        if lowest is not None and lowest > 2.0:
            logger.info(
                "رد شدن %s به‌عنوان کار جدید (شروع از چپتر %s)",
                series_key,
                lowest,
            )
            self.storage.mark_seen(series_key, full_chapters)
            return False
        return True

    def _new_chapters(
        self, series_key: str, chapters: list[Chapter], *, allow_new_series: bool = False
    ) -> list[Chapter]:
        if self.storage.is_new_series(series_key):
            if allow_new_series:
                logger.info("کار جدید در فید پیدا شد: %s", series_key)
                return list(chapters)
            logger.info("سری %s برای اولین بار ثبت شد (بدون اعلان)", series_key)
            return []
        seen = self.storage.seen_ids(series_key)
        return [chapter for chapter in chapters if chapter.chapter_id not in seen]

    @staticmethod
    def _series_url(chapter: Chapter) -> str:
        return infer_series_url(chapter) or chapter.url

    async def _pause(self) -> None:
        if self.settings.request_delay:
            await asyncio.sleep(self.settings.request_delay)
