from __future__ import annotations

import asyncio
import shutil
import zipfile

from manhwa_bot.downloader import (
    download_chapter_zip,
    extract_chapter_images,
    parse_html_chapter_images,
    parse_ts_reader_images,
    safe_zip_base_name,
)


class FakeMediaFetcher:
    def __init__(self, html: str = "", payload=None, files: dict[str, tuple[bytes, str]] | None = None):
        self.html = html
        self.payload = payload
        self.files = files or {}

    async def get_text(self, url, params=None, headers=None):
        return self.html

    async def get_json(self, url, params=None, headers=None):
        return self.payload

    async def get_bytes(self, url, params=None, headers=None):
        return self.files[url]


def test_parse_ts_reader_images():
    html = """
    <script>ts_reader.run({"sources":[{"images":["https://cdn.example.com/1.webp","https://cdn.example.com/2.webp"]}]});</script>
    """
    assert parse_ts_reader_images(html) == [
        "https://cdn.example.com/1.webp",
        "https://cdn.example.com/2.webp",
    ]


def test_parse_html_chapter_images_filters_non_pages_and_resolves_relative():
    html = """
    <main>
      <img src="/uploads/settings/logo-123.webp" />
      <img src="https://cdn.example.com/featured/promo.gif" />
      <img data-src="/uploads/series/abc/c1/p0001.webp" />
      <img data-lazy-src="/uploads/series/abc/c1/p0002.webp" />
      <img src="https://cdn.example.com/thumbnail_202x120.jpg" />
    </main>
    """
    urls = parse_html_chapter_images(html, "https://elftoon.net/series/abc/chapter/1", "https://elftoon.net")
    assert urls == [
        "https://elftoon.net/uploads/series/abc/c1/p0001.webp",
        "https://elftoon.net/uploads/series/abc/c1/p0002.webp",
    ]


def test_parse_html_chapter_images_asura_escaped_fallback():
    html = (
        '<astro-island props="{&quot;url&quot;:[0,&quot;https://cdn.asurascans.com/asura-images/'
        'chapters/foo/1/001.webp?v=1&quot;],&quot;next&quot;:[0,&quot;https://cdn.asurascans.com/'
        'asura-images/chapters/foo/1/002.webp?v=1&quot;]}"></astro-island>'
    )
    urls = parse_html_chapter_images(html, "https://asurascans.com/comics/foo/chapter/1", "https://asurascans.com")
    assert urls == [
        "https://cdn.asurascans.com/asura-images/chapters/foo/1/001.webp?v=1",
        "https://cdn.asurascans.com/asura-images/chapters/foo/1/002.webp?v=1",
    ]


def test_mangadex_extract_chapter_images():
    fetcher = FakeMediaFetcher(
        payload={
            "baseUrl": "https://uploads.mangadex.org",
            "chapter": {"hash": "abc123", "data": ["1-a.png", "2-b.jpg"]},
        }
    )
    urls = asyncio.run(
        extract_chapter_images(
            fetcher,
            "mangadex",
            "https://mangadex.org/chapter/11111111-2222-3333-4444-555555555555",
        )
    )
    assert urls == [
        "https://uploads.mangadex.org/data/abc123/1-a.png",
        "https://uploads.mangadex.org/data/abc123/2-b.jpg",
    ]


def test_download_chapter_zip_creates_archive_and_splits():
    img1 = "https://cdn.example.com/1.webp"
    img2 = "https://cdn.example.com/2.webp"
    html = f'<script>ts_reader.run({{"images":["{img1}","{img2}"]}});</script>'
    fetcher = FakeMediaFetcher(
        html=html,
        files={
            img1: (b"A" * 1000, "image/webp"),
            img2: (b"B" * 1000, "image/webp"),
        },
    )
    temp_dir, parts, count = asyncio.run(
        download_chapter_zip(fetcher, "kingofshojo", "https://example.com/ch-1", "My Manhwa: Test!", "12")
    )
    try:
        assert count == 2
        assert len(parts) == 1
        filename, zip_path = parts[0]
        assert filename == "My_Manhwa_Test_Ch12.zip"
        with zipfile.ZipFile(zip_path, "r") as zf:
            assert zf.namelist() == ["001.webp", "002.webp"]
            assert zf.read("001.webp") == b"A" * 1000
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    # Check splitting when max_zip_bytes is smaller than combined payload
    temp_dir2, parts2, count2 = asyncio.run(
        download_chapter_zip(
            fetcher,
            "kingofshojo",
            "https://example.com/ch-1",
            "Split Series",
            "3",
            max_zip_bytes=1200,
        )
    )
    try:
        assert count2 == 2
        assert [p[0] for p in parts2] == ["Split_Series_Ch3_Part1.zip", "Split_Series_Ch3_Part2.zip"]
    finally:
        shutil.rmtree(temp_dir2, ignore_errors=True)


def test_safe_zip_base_name():
    assert safe_zip_base_name('Bad/Name:*?"<>|', "12.5") == "BadName_Ch12.5"


def test_parse_html_chapter_images_extracts_all_nextjs_relative_pages_sorted():
    html = """
    <main>
      <img src="/uploads/series/my-manhwa/c12/p0010.jpg" />
      <img src="/uploads/series/my-manhwa/c12/p0002.jpg" />
    </main>
    <script>
      self.__next_f.push([1, "pages:[/uploads/series/my-manhwa/c12/p0001.jpg,/uploads/series/my-manhwa/c12/p0002.jpg,/uploads/series/my-manhwa/c12/p0010.jpg]"]);
    </script>
    """
    urls = parse_html_chapter_images(
        html,
        "https://kaynscans.com/series/comic/my-manhwa/chapter/1",
        "https://kaynscans.com",
    )
    assert urls == [
        "https://kaynscans.com/uploads/series/my-manhwa/c12/p0001.jpg",
        "https://kaynscans.com/uploads/series/my-manhwa/c12/p0002.jpg",
        "https://kaynscans.com/uploads/series/my-manhwa/c12/p0010.jpg",
    ]
