from __future__ import annotations

import json
from pathlib import Path

import pytest

from manhwa_bot.sources.html_site import CssSiteSource, SiteConfig, parse_chapter_number
from manhwa_bot.sources.mangadex import parse_chapter_payload, parse_id

FIXTURES = Path(__file__).parent / "fixtures"


class DummyFetcher:
    def __init__(self, payload=None, text: str = "") -> None:
        self.payload = payload
        self.text = text
        self.calls: list[tuple[str, dict | None]] = []

    async def get_json(self, url, params=None, headers=None):
        self.calls.append((url, params))
        return self.payload

    async def get_text(self, url, params=None, headers=None):
        self.calls.append((url, params))
        return self.text


def asura_config() -> SiteConfig:
    return SiteConfig.from_dict(
        {
            "name": "asura",
            "base_url": "https://asuracomic.net",
            "latest_url": "https://asuracomic.net/",
            "list_selector": "a[href*='/chapter/']",
            "chapter_url_regex": "/series/(?P<slug>[^/]+)/chapter/(?P<chapter>[^/]+)",
        }
    )


def test_mangadex_payload_is_parsed_and_orphans_dropped():
    payload = json.loads((FIXTURES / "mangadex_chapters.json").read_text())
    chapters = parse_chapter_payload(payload)

    assert [c.chapter_id for c in chapters] == [
        "b1a1a1a1-1111-4111-8111-111111111111",
        "e4d4d4d4-4444-4444-8444-444444444444",
    ]
    first = chapters[0]
    assert first.series_title == "Solo Leveling: Ragnarok"
    assert first.chapter_label == "45"
    assert first.url == "https://mangadex.org/chapter/b1a1a1a1-1111-4111-8111-111111111111"
    assert first.series_key == "mangadex:c2b2b2b2-2222-4222-8222-222222222222"
    assert chapters[1].series_title == "Tower of God"


def test_mangadex_id_is_extracted_from_url():
    url = "https://mangadex.org/title/c2b2b2b2-2222-4222-8222-222222222222/solo-leveling"
    assert parse_id(url) == "c2b2b2b2-2222-4222-8222-222222222222"
    with pytest.raises(ValueError):
        parse_id("no id here")


def test_asura_html_is_parsed_without_duplicates():
    html = (FIXTURES / "asura_latest.html").read_text()
    source = CssSiteSource(DummyFetcher(), asura_config())

    chapters = source.parse_chapters(html, "https://asuracomic.net/")

    assert len(chapters) == 3
    assert chapters[0].series_id == "solo-leveling-ragnarok"
    assert chapters[0].chapter_label == "45"
    assert chapters[0].series_title == "Solo Leveling Ragnarok"
    assert chapters[0].url == "https://asuracomic.net/series/solo-leveling-ragnarok/chapter/45"
    assert chapters[1].chapter_label == "12.5"
    assert chapters[1].series_id == "tower-of-god"
    assert chapters[2].chapter_label == "301"


def test_chapter_number_extraction():
    assert parse_chapter_number("Series Chapter 12.5") == "12.5"
    assert parse_chapter_number("Series Chapter-7") == "7"
    assert parse_chapter_number("no numbers") == ""


def test_site_config_requires_core_keys():
    with pytest.raises(ValueError):
        SiteConfig.from_dict({"name": "half"})


def test_series_page_ignores_noscript_and_share_links():
    html = """
    <html>
      <body>
        <noscript><h1>JavaScript Required</h1></noscript>
        <div class="wrapper">
          <h1>Real Manhwa Title</h1>
          <a href="https://wa.me/?text=https://asuracomic.net/series/my-manhwa">WhatsApp</a>
          <a href="https://asuracomic.net/wp-login.php?redirect_to=https://asuracomic.net/series/my-manhwa">Log In to Comment</a>
          <a href="/series/my-manhwa/chapter/44">Latest: Chapter 44</a>
        </div>
      </body>
    </html>
    """
    source = CssSiteSource(DummyFetcher(text=html), asura_config())
    import asyncio

    chapters = asyncio.run(source.series_chapters("my-manhwa"))
    assert len(chapters) == 1
    assert chapters[0].series_title == "Real Manhwa Title"
    assert chapters[0].chapter_label == "44"


def test_series_page_skips_generic_h1_and_extracts_script_chapters():
    import asyncio

    html = """
    <html>
      <head><meta property="og:title" content="Proper Series Name" /></head>
      <body>
        <h1>WhatsApp</h1>
        <a href="/series/my-manhwa/chapter-1">Chapter 1</a>
        <a href="/series/other-series/chapter-99">Chapter 99</a>
        <script>
          initialChapters:[{id:1,slug:"chapter-106",number:106,title:"Finale",chapterStatus:"PUBLIC"}]
        </script>
      </body>
    </html>
    """
    cfg = SiteConfig.from_dict(
        {
            "name": "vortexscans",
            "label": "Vortex Scans",
            "base_url": "https://vortexscans.org",
            "latest_url": "https://vortexscans.org/",
            "list_selector": "a[href*='/chapter-']",
            "chapter_url_regex": "/series/(?P<slug>[^/]+)/chapter-(?P<chapter>[0-9]+(?:\\.[0-9]+)?)",
        }
    )
    assert cfg.extra["label"] == "Vortex Scans"
    source = CssSiteSource(DummyFetcher(text=html), cfg)
    chapters = asyncio.run(source.series_chapters("my-manhwa"))
    assert [c.chapter_label for c in chapters] == ["106", "1"]
    assert all(c.series_title == "Proper Series Name" for c in chapters)
    assert all(c.series_id == "my-manhwa" for c in chapters)


def test_series_page_does_not_return_unrelated_sidebar_chapters():
    import asyncio

    html = """
    <html>
      <body>
        <h1>Empty Series</h1>
        <a href="/series/sidebar-a/chapter-50">Ch 50</a>
        <a href="/series/sidebar-b/chapter-12">Ch 12</a>
      </body>
    </html>
    """
    source = CssSiteSource(DummyFetcher(text=html), asura_config())
    assert asyncio.run(source.series_chapters("empty-series")) == []
