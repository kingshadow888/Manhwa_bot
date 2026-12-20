from __future__ import annotations

from datetime import datetime, timezone

from manhwa_bot.bot import (
    chapter_message,
    detect_source_from_url,
    fa,
    format_interval_fa,
    notification_message,
    parse_follow_args,
    seconds_until_next_aligned_run,
    series_reference,
)
from manhwa_bot.engine import ChatNotification
from manhwa_bot.models import Chapter
from manhwa_bot.sources.html_site import CssSiteSource, SiteConfig
from manhwa_bot.sources.mangadex import MangaDexSource


def chapter(label="12", series_title="Solo Leveling: Ragnarok", title=""):
    return Chapter(
        source="mangadex",
        series_id="abc",
        series_title=series_title,
        chapter_id=f"ch-{label}",
        chapter_label=label,
        title=title,
        url="https://mangadex.org/chapter/xyz",
    )


def test_persian_digits_and_html_escaping():
    assert fa(12) == "۱۲"
    message = chapter_message(chapter(series_title='A <b> & "B"'))
    assert "A &lt;b&gt; &amp;" in message
    assert "چپتر <b>۱۲</b> منتشر شد" in message
    assert 'href="https://mangadex.org/chapter/xyz"' in message


def test_single_chapter_notification_includes_series_page():
    message = chapter_message(chapter(), "https://mangadex.org/title/abc")
    assert "صفحه سری" in message


def test_batch_notification_lists_every_chapter():
    notification = ChatNotification(
        chat_id=1,
        chapters=[chapter("14"), chapter("13")],
        series_title="Solo Leveling: Ragnarok",
        series_url="https://mangadex.org/title/abc",
    )
    message = notification_message(notification)
    assert "۲ چپتر جدید" in message
    assert "چپتر ۱۴" in message and "چپتر ۱۳" in message


def test_follow_arguments():
    assert parse_follow_args(["mangadex", "https://x/title/abc"]) == (
        "mangadex",
        "https://x/title/abc",
    )
    assert parse_follow_args(["mangadex"]) is None
    assert parse_follow_args([]) is None


def test_series_reference_extracts_mangadex_id():
    url = "https://mangadex.org/title/a1c7c817-4e59-43b7-9365-09675a149a6f/one-piece"
    assert series_reference(url) == "a1c7c817-4e59-43b7-9365-09675a149a6f"
    assert series_reference("a1c7c817-4e59-43b7-9365-09675a149a6f") == (
        "a1c7c817-4e59-43b7-9365-09675a149a6f"
    )


def test_new_series_notification_shows_badge():
    notification = ChatNotification(
        chat_id=1,
        chapters=[chapter("1")],
        series_title="Solo Leveling: Ragnarok",
        series_url="https://mangadex.org/title/abc",
        is_new_series=True,
    )
    message = notification_message(notification)
    assert "💠 کار جدید" in message


def test_detect_source_from_url_and_interval_formatting():
    sources = {
        "mangadex": MangaDexSource(None),
        "asura": CssSiteSource(
            None,
            SiteConfig.from_dict(
                {
                    "name": "asura",
                    "base_url": "https://asurascans.com",
                    "latest_url": "https://asurascans.com/",
                    "list_selector": "a",
                }
            ),
        ),
    }
    assert detect_source_from_url("https://asurascans.com/comics/eleceed", sources) == "asura"
    assert detect_source_from_url("https://www.asurascans.com/comics/eleceed", sources) == "asura"
    assert detect_source_from_url("https://mangadex.org/title/abc", sources) == "mangadex"
    assert detect_source_from_url("https://unknown.example/abc", sources) is None
    assert format_interval_fa(360) == "هر ۶ ساعت یه بار"
    assert format_interval_fa(15) == "هر ۱۵ دقیقه یه بار"
    assert "زوج" in format_interval_fa(120, align_hour=0)
    assert "فرد" in format_interval_fa(120, align_hour=1)


def test_seconds_until_next_aligned_run():
    now = datetime(2026, 12, 20, 19, 30, 0, tzinfo=timezone.utc)
    # align_hour=0 with 120-min interval -> next tick is 20:00 (1800s)
    assert seconds_until_next_aligned_run(120, 0, timezone.utc, now) == 1800.0
    # align_hour=1 with 120-min interval -> next tick is 21:00 (5400s)
    assert seconds_until_next_aligned_run(120, 1, timezone.utc, now) == 5400.0
    # exactly on tick -> next tick is 2 hours later (7200s)
    exact = datetime(2026, 12, 20, 20, 0, 0, tzinfo=timezone.utc)
    assert seconds_until_next_aligned_run(120, 0, timezone.utc, exact) == 7200.0
    # crossing midnight
    late = datetime(2026, 12, 20, 23, 15, 0, tzinfo=timezone.utc)
    assert seconds_until_next_aligned_run(120, 0, timezone.utc, late) == 2700.0


def test_chapter_message_respects_series_title_override():
    ch = chapter(series_title="WhatsApp", label="69")
    msg = chapter_message(ch, "https://example.com/s", series_title_override="Real Title")
    assert "Real Title" in msg
    assert "WhatsApp" not in msg


def test_resolve_download_target_latest_and_direct():
    import asyncio
    from manhwa_bot.bot import ManhwaBot
    from manhwa_bot.models import Series

    class DummySrc:
        async def resolve_series(self, ref):
            return Series("mangadex", "abc", "Frost Blade", "https://mangadex.org/title/abc")

        async def series_chapters(self, sid):
            return [chapter("42", series_title="Frost Blade"), chapter("41", series_title="Frost Blade")]

    bot = ManhwaBot.__new__(ManhwaBot)
    bot.sources = {
        "mangadex": DummySrc(),
        "asura": CssSiteSource(
            None,
            SiteConfig.from_dict(
                {
                    "name": "asura",
                    "base_url": "https://asurascans.com",
                    "latest_url": "https://asurascans.com/",
                    "list_selector": "a",
                    "chapter_url_regex": "/comics/(?P<slug>[^/]+)/chapter/(?P<chapter>[^/?#]+)",
                }
            ),
        ),
    }

    # Series URL -> picks latest chapter (42)
    src, url, title, label = asyncio.run(
        bot._resolve_download_target_from_url("https://mangadex.org/title/abc")
    )
    assert (src, title, label) == ("mangadex", "Frost Blade", "42")
    assert url == "https://mangadex.org/chapter/xyz"

    # Direct chapter URL -> uses exact URL
    src2, url2, title2, label2 = asyncio.run(
        bot._resolve_download_target_from_url("https://asurascans.com/comics/solo-leveling/chapter/105")
    )
    assert (src2, url2, title2, label2) == (
        "asura",
        "https://asurascans.com/comics/solo-leveling/chapter/105",
        "Solo Leveling",
        "105",
    )

    # Inline glass menu includes the new download-latest button
    markup = bot._main_inline_markup()
    callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "nav:dl" in callbacks
    assert "nav:list" in callbacks
    assert "nav:settings" in callbacks
