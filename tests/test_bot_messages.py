from __future__ import annotations

from manhwa_bot.bot import (
    chapter_message,
    fa,
    notification_message,
    parse_follow_args,
    series_reference,
)
from manhwa_bot.engine import ChatNotification
from manhwa_bot.models import Chapter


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
    assert "چپتر ۱۲ منتشر شد" in message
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
    assert "🆕 کار جدید:" in message
