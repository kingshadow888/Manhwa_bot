from __future__ import annotations

import asyncio
import json

from manhwa_bot.config import Settings
from manhwa_bot.engine import UpdateEngine
from manhwa_bot.models import Chapter, Series
from manhwa_bot.sources.base import Source
from manhwa_bot.storage import StateStore


def chapter(label: str, chapter_id: str | None = None, series_id: str = "s1") -> Chapter:
    return Chapter(
        source="fake",
        series_id=series_id,
        series_title="Fake Series",
        chapter_id=chapter_id or f"ch-{label}",
        chapter_label=label,
        title="",
        url=f"https://fake.example/series/{series_id}/chapter/{label}",
    )


class FakeSource(Source):
    name = "fake"

    def __init__(self, latest=None, per_series=None, fail=False):
        self.latest = latest or []
        self.per_series = per_series or {}
        self.fail = fail
        self.latest_calls = 0

    async def latest_chapters(self):
        self.latest_calls += 1
        if self.fail:
            raise RuntimeError("boom")
        return list(self.latest)

    async def series_chapters(self, series_id):
        return list(self.per_series.get(series_id, []))

    async def resolve_series(self, reference):
        return Series(self.name, reference, "Fake Series", f"https://fake.example/series/{reference}")


def make_settings(tmp_path, feed_enabled=True, sources=("fake",), feed_new_series_only=False):
    return Settings(
        feed_enabled=feed_enabled,
        feed_new_series_only=feed_new_series_only,
        feed_sources=tuple(sources),
        interval_minutes=15,
        state_path=tmp_path / "state.json",
        sites_path=tmp_path / "sites.json",
        request_delay=0,
    )


def build(tmp_path, source, feed_enabled=True, feed_new_series_only=False):
    storage = StateStore(tmp_path / "state.json")
    settings = make_settings(
        tmp_path, feed_enabled=feed_enabled, feed_new_series_only=feed_new_series_only
    )
    engine = UpdateEngine(storage, {"fake": source}, settings)
    return storage, engine


def test_first_run_does_not_announce_but_records(tmp_path):
    source = FakeSource(latest=[chapter("1"), chapter("2")])
    storage, engine = build(tmp_path, source)
    storage.set_feed(111, True)

    report = asyncio.run(engine.check())

    assert report.notifications == []
    assert storage.seen_ids("fake:s1") == {"ch-1", "ch-2"}


def test_new_chapter_is_announced_once(tmp_path):
    source = FakeSource(latest=[chapter("1")])
    storage, engine = build(tmp_path, source)
    storage.set_feed(111, True)
    asyncio.run(engine.check())

    source.latest = [chapter("2"), chapter("1")]
    report = asyncio.run(engine.check())
    assert [n.chat_id for n in report.notifications] == [111]
    assert [c.chapter_label for c in report.notifications[0].chapters] == ["2"]

    report_again = asyncio.run(engine.check())
    assert report_again.notifications == []


def test_followed_series_notifies_only_followers(tmp_path):
    source = FakeSource(latest=[], per_series={"s9": [chapter("1", series_id="s9")]})
    storage, engine = build(tmp_path, source, feed_enabled=False)
    storage.add_follow(222, "fake:s9")

    first = asyncio.run(engine.check())
    assert first.notifications == []

    source.per_series["s9"] = [chapter("2", series_id="s9"), chapter("1", series_id="s9")]
    second = asyncio.run(engine.check())
    assert [n.chat_id for n in second.notifications] == [222]
    assert storage.series_info("fake:s9")["last"] == "2"


def test_multiple_new_chapters_are_batched(tmp_path):
    source = FakeSource(latest=[chapter("1")])
    storage, engine = build(tmp_path, source)
    storage.set_feed(111, True)
    asyncio.run(engine.check())

    source.latest = [chapter("4"), chapter("3"), chapter("2"), chapter("1")]
    report = asyncio.run(engine.check())
    assert len(report.notifications) == 1
    assert [c.chapter_label for c in report.notifications[0].chapters] == ["4", "3", "2"]


def test_source_failure_is_reported_not_fatal(tmp_path):
    source = FakeSource(fail=True)
    storage, engine = build(tmp_path, source)
    storage.set_feed(111, True)

    report = asyncio.run(engine.check())
    assert report.errors and "fake" in report.errors[0]
    assert report.notifications == []


def test_state_file_is_written_atomically_and_reloads(tmp_path):
    storage, _ = build(tmp_path, FakeSource())
    storage.add_follow(333, "fake:s1")
    path = tmp_path / "state.json"

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["chats"]["333"]["follows"] == ["fake:s1"]

    reloaded = StateStore(path)
    assert reloaded.follows(333) == ["fake:s1"]
    assert not list(tmp_path.glob("*.tmp"))


def test_corrupt_state_file_falls_back_to_empty(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")
    storage = StateStore(path)
    assert storage.follows(1) == []


def test_new_series_in_feed_is_announced_after_baseline(tmp_path):
    source = FakeSource(latest=[chapter("1", series_id="s1")])
    storage, engine = build(tmp_path, source)
    storage.set_feed(111, True)

    first = asyncio.run(engine.check())
    assert first.notifications == []

    source.latest = [chapter("1", chapter_id="ch-new-1", series_id="s2"), chapter("1", series_id="s1")]
    second = asyncio.run(engine.check())
    assert len(second.notifications) == 1
    assert second.notifications[0].chat_id == 111
    assert second.notifications[0].is_new_series is True
    assert [c.chapter_id for c in second.notifications[0].chapters] == ["ch-new-1"]

    third = asyncio.run(engine.check())
    assert third.notifications == []


def test_feed_new_series_only_announces_only_chapter_one(tmp_path):
    source = FakeSource(latest=[chapter("10", series_id="s1")])
    storage, engine = build(tmp_path, source, feed_new_series_only=True)
    storage.set_feed(111, True)

    # Baseline run: nothing announced
    assert asyncio.run(engine.check()).notifications == []

    # Existing series gets ch 11, and an unseen series appears at ch 45 -> NOT chapter 1, ignored!
    source.latest = [
        chapter("11", series_id="s1"),
        chapter("45", chapter_id="ch-45", series_id="s-old"),
        chapter("10", series_id="s1"),
    ]
    assert asyncio.run(engine.check()).notifications == []

    # Brand new series appears with chapter 1 -> announced!
    source.latest = [
        chapter("1", chapter_id="ch-brand-new-1", series_id="s-brand-new"),
        chapter("11", series_id="s1"),
    ]
    report = asyncio.run(engine.check())
    assert len(report.notifications) == 1
    assert report.notifications[0].chat_id == 111
    assert report.notifications[0].is_new_series is True
    assert [c.chapter_label for c in report.notifications[0].chapters] == ["1"]

    # Followed series still gets chapter 12 even when feed_new_series_only=True
    storage.add_follow(111, "fake:s1")
    source.per_series["s1"] = [chapter("12", series_id="s1"), chapter("11", series_id="s1")]
    follow_report = asyncio.run(engine.check())
    assert len(follow_report.notifications) == 1
    assert [c.chapter_label for c in follow_report.notifications[0].chapters] == ["12"]


def test_old_series_with_chapter_15_on_series_page_is_not_announced_as_new(tmp_path):
    source = FakeSource(
        latest=[chapter("10", series_id="s1")],
        per_series={
            "s-old-reupload": [
                chapter("15", chapter_id="ch-15", series_id="s-old-reupload"),
                chapter("1", chapter_id="ch-reup-1", series_id="s-old-reupload"),
            ]
        },
    )
    storage, engine = build(tmp_path, source, feed_new_series_only=True)
    storage.set_feed(111, True)
    assert asyncio.run(engine.check()).notifications == []

    # Homepage/API shows a chapter 1 re-upload, but series page already has chapter 15!
    source.latest = [
        chapter("1", chapter_id="ch-reup-1", series_id="s-old-reupload"),
        chapter("10", series_id="s1"),
    ]
    report = asyncio.run(engine.check())
    assert report.notifications == []


def test_mangadex_series_url_is_preserved_after_mark_seen(tmp_path):
    storage = StateStore(tmp_path / "state.json")
    series_id = "c2b2b2b2-2222-4222-8222-222222222222"
    series_key = f"mangadex:{series_id}"
    expected_url = f"https://mangadex.org/title/{series_id}"
    storage.remember_series(series_key, "Solo Leveling", expected_url, "mangadex")
    ch = Chapter(
        source="mangadex",
        series_id=series_id,
        series_title="Solo Leveling",
        chapter_id="b1a1a1a1-1111-4111-8111-111111111111",
        chapter_label="10",
        title="",
        url="https://mangadex.org/chapter/b1a1a1a1-1111-4111-8111-111111111111",
    )
    storage.mark_seen(series_key, [ch])
    assert storage.series_info(series_key)["url"] == expected_url


def test_engine_prefers_stored_title_over_whatsapp_and_persists_downloads(tmp_path):
    bad_ch = Chapter(
        source="fake",
        series_id="s-bad",
        series_title="WhatsApp",
        chapter_id="ch-69",
        chapter_label="69",
        title="",
        url="https://fake.example/series/s-bad/chapter/69",
    )
    old_ch = Chapter(
        source="fake",
        series_id="s-bad",
        series_title="Real Stored Name",
        chapter_id="ch-68",
        chapter_label="68",
        title="",
        url="https://fake.example/series/s-bad/chapter/68",
    )
    source = FakeSource(per_series={"s-bad": [old_ch]})
    storage, engine = build(tmp_path, source, feed_enabled=False)
    storage.add_follow(555, "fake:s-bad")
    asyncio.run(engine.check())

    source.per_series["s-bad"] = [bad_ch, old_ch]
    report = asyncio.run(engine.check())
    assert len(report.notifications) == 1
    assert report.notifications[0].series_title == "Real Stored Name"

    storage.save_download("tok1", {"source": "fake", "url": bad_ch.url, "title": "Real Stored Name", "label": "69"})
    reloaded = StateStore(tmp_path / "state.json")
    assert reloaded.get_download("tok1")["label"] == "69"


def test_mass_release_and_homepage_without_chapter_1_are_detected(tmp_path):
    source = FakeSource(
        latest=[chapter("20", series_id="existing")],
        per_series={
            "s-mass": [chapter(str(i), chapter_id=f"m-{i}", series_id="s-mass") for i in range(6, 0, -1)],
            "s-late-start": [chapter(str(i), chapter_id=f"l-{i}", series_id="s-late-start") for i in range(8, 4, -1)],
        },
    )
    storage, engine = build(tmp_path, source, feed_new_series_only=True)
    storage.set_feed(111, True)
    assert asyncio.run(engine.check()).notifications == []

    # s-mass only shows ch 4,5,6 on homepage, but series page confirms ch 1..6 -> announced!
    # s-late-start shows ch 6,7,8 on homepage, and series page starts at ch 5 -> NOT announced!
    source.latest = [
        chapter("6", chapter_id="m-6", series_id="s-mass"),
        chapter("5", chapter_id="m-5", series_id="s-mass"),
        chapter("4", chapter_id="m-4", series_id="s-mass"),
        chapter("8", chapter_id="l-8", series_id="s-late-start"),
        chapter("7", chapter_id="l-7", series_id="s-late-start"),
        chapter("20", series_id="existing"),
    ]
    report = asyncio.run(engine.check())
    assert [n.series_key for n in report.notifications] == ["fake:s-mass"]
    assert report.notifications[0].is_new_series is True
