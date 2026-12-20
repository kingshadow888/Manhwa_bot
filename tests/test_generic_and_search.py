from __future__ import annotations

import asyncio

from manhwa_bot.engine import split_series_key
from manhwa_bot.models import Chapter, Series
from manhwa_bot.search import (
    extract_chapter_number_from_url,
    extract_title_query_from_url,
    find_chapter_matches,
    search_alternatives,
)
from manhwa_bot.sources.generic import (
    GenericSiteSource,
    is_safe_public_url,
    parse_generic_series_chapters,
)


class FakeSearchFetcher:
    def __init__(self, html_by_host: dict[str, str] | None = None, md_payload=None):
        self.html_by_host = html_by_host or {}
        self.md_payload = md_payload or {"data": []}

    async def get_text(self, url, params=None, headers=None):
        for host, body in self.html_by_host.items():
            if host in url:
                return body
        return ""

    async def get_json(self, url, params=None, headers=None):
        return self.md_payload


def test_split_series_key_handles_auto_url():
    source, sid = split_series_key("auto:https://newsite.example/manga/my-hero")
    assert source == "auto"
    assert sid == "https://newsite.example/manga/my-hero"


def test_is_safe_public_url_blocks_local_and_private():
    assert is_safe_public_url("http://127.0.0.1/series/foo") is False
    assert is_safe_public_url("http://localhost:8080/series/foo") is False
    assert is_safe_public_url("http://192.168.1.5/series/foo") is False
    assert is_safe_public_url("ftp://example.com/series/foo") is False
    assert is_safe_public_url("https://example.com/manga/foo") is True


def test_parse_generic_series_chapters_filters_sidebar_and_reads_script():
    html = """
    <html>
      <head><meta property="og:title" content="Shadow Blade - Read Online | CoolScans" /></head>
      <body>
        <h1>WhatsApp</h1>
        <a href="/manga/shadow-blade/chapter-1">Ch 1</a>
        <a href="/manga/shadow-blade/chapter-2">Ch 2</a>
        <a href="/manga/other-popular-comic/chapter-99">Ch 99</a>
        <script>
          initialChapters:[{id:3,slug:"chapter-3",number:3,title:"New",chapterStatus:"PUBLIC"}]
        </script>
      </body>
    </html>
    """
    title, chapters = parse_generic_series_chapters(html, "https://coolscans.example/manga/shadow-blade")
    assert title == "Shadow Blade"
    assert [c.chapter_label for c in chapters] == ["3", "2", "1"]
    assert all(c.series_id == "https://coolscans.example/manga/shadow-blade" for c in chapters)


def test_generic_source_resolve_strips_chapter_url():
    html = """
    <html>
      <body>
        <h1>Dragon Heir</h1>
        <a href="/comics/dragon-heir/chapter/10">Chapter 10</a>
        <a href="/comics/dragon-heir/chapter/9">Chapter 9</a>
      </body>
    </html>
    """
    source = GenericSiteSource(FakeSearchFetcher({"dragon.example": html}))
    series = asyncio.run(source.resolve_series("https://dragon.example/comics/dragon-heir/chapter/10"))
    assert series.source == "auto"
    assert series.series_id == "https://dragon.example/comics/dragon-heir"
    assert series.title == "Dragon Heir"


def test_extract_title_query_from_aggregator_urls():
    assert extract_title_query_from_url("https://comix.li/title/2e7k-solo-leveling") == "solo leveling"
    assert (
        extract_title_query_from_url(
            "https://asurascans.com/comics/a-dragonslayers-peerless-regression-a2cee785/chapter/116"
        )
        == "a dragonslayers peerless regression"
    )
    assert extract_title_query_from_url("https://comix.ws/title/the-villainess-chapter-12") == "the villainess"


def test_search_alternatives_ranks_manhwa_sites_and_mangadex():
    fetcher = FakeSearchFetcher(
        html_by_host={
            "rokaricomics.com": '<a href="https://rokaricomics.com/manga/villainess-life/">Starting Villainess Life Chapter 2</a>',
            "kingofshojo.com": '<a href="https://kingofshojo.com/manga/?type=manhwa">Manhwa</a>',
        },
        md_payload={
            "data": [
                {
                    "id": "11111111-2222-3333-4444-555555555555",
                    "attributes": {"title": {"en": "Villainess Life"}, "originalLanguage": "ko"},
                }
            ]
        },
    )
    results = asyncio.run(
        search_alternatives(fetcher, "villainess life", enabled_sources={"rokari", "kingofshojo", "mangadex"})
    )
    assert [r.source for r in results] == ["rokari", "mangadex"]
    assert results[0].url == "https://rokaricomics.com/manga/villainess-life/"


def test_comix_chapter_url_extraction_and_exact_chapter_match():
    url = "https://comix.li/title/2e7k-villainess-life/99912-chapter-12.5"
    assert extract_title_query_from_url(url) == "villainess life"
    assert extract_chapter_number_from_url(url) == "12.5"
    assert extract_chapter_number_from_url("https://comix.li/title/2e7k-villainess-life") is None

    class DummyMatchSrc:
        async def resolve_series(self, ref):
            return Series("rokari", "villainess-life", "Villainess Life", ref)

        async def series_chapters(self, sid):
            return [
                Chapter("rokari", sid, "Villainess Life", "c13", "13", "", "https://rokari.test/ch-13"),
                Chapter("rokari", sid, "Villainess Life", "c125", "12.5", "", "https://rokari.test/ch-12-5"),
            ]

    fetcher = FakeSearchFetcher(
        html_by_host={
            "rokaricomics.com": '<a href="https://rokaricomics.com/manga/villainess-life/">Villainess Life</a>',
        }
    )
    matches = asyncio.run(
        find_chapter_matches(
            fetcher,
            {"rokari": DummyMatchSrc()},
            "villainess life",
            target_chapter="12.5",
            enabled_sources={"rokari"},
        )
    )
    assert len(matches) == 1
    assert matches[0].chapter_label == "12.5"
    assert matches[0].chapter_url == "https://rokari.test/ch-12-5"
    assert matches[0].exact_match is True
