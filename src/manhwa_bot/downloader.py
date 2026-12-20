"""Extract chapter page images and package them into Telegram-ready ZIP archive(s)."""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import re
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from manhwa_bot.http import Fetcher, FetchError

logger = logging.getLogger(__name__)

MANGADEX_API_BASE = "https://api.mangadex.org"
MANGADEX_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
TS_READER_IMAGES_RE = re.compile(r'"images"\s*:\s*(\[[^\]]+\])')
CHAPTER_ASSET_URL_RE = re.compile(
    r'https?://[^"\'\s<>]+?/(?:chapters|chapter|uploads/series)/[^"\'\s<>]+?\.(?:webp|jpe?g|png)(?:\?[^"\'\s<>]*)?',
    re.IGNORECASE,
)
RELATIVE_SERIES_PAGE_RE = re.compile(
    r'/uploads/series/[^/"\'\s<>\\,]+/[^/"\'\s<>\\,]+/p(\d+)[^/"\'\s<>\\,\]]*\.(?:webp|jpe?g|png)',
    re.IGNORECASE,
)
SAFE_FILENAME_RE = re.compile(r'[^\w\-. ]+', re.UNICODE)

# Telegram Bot API upload limit is 50 MB; keep safe headroom.
DEFAULT_MAX_ZIP_BYTES = 48 * 1024 * 1024

_IGNORED_IMG_PARTS = (
    "logo",
    "avatar",
    "gravatar",
    "favicon",
    "icon",
    "emoji",
    "banner",
    "featured/",
    "covers/",
    "cover-",
    "thumbnail_",
    "cropped-",
    "discord",
    "telegram",
    "patreon",
    "kofi",
    "ko-fi",
    "paypal",
    "/_next/image",
    "wp-includes/",
    "doubleclick",
    "googlesyndication",
)

_CONTENT_TYPE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
}


class DownloadError(RuntimeError):
    """Raised when chapter images cannot be extracted or downloaded."""


def safe_zip_base_name(series_title: str, chapter_label: str) -> str:
    title = SAFE_FILENAME_RE.sub("", (series_title or "chapter")).strip(" .-_")
    title = re.sub(r"\s+", "_", title)[:60] or "chapter"
    label = SAFE_FILENAME_RE.sub("", (chapter_label or "x")).strip(" .-_")
    label = re.sub(r"\s+", "_", label)[:16] or "x"
    return f"{title}_Ch{label}"


def _is_valid_page_url(url: str) -> bool:
    if not url:
        return False
    lower = url.lower()
    if lower.startswith(("data:", "blob:", "javascript:")):
        return False
    if lower.split("?", 1)[0].endswith((".gif", ".svg", ".ico")):
        return False
    if any(marker in lower for marker in _IGNORED_IMG_PARTS):
        return False
    return True


def _dedupe(urls: list[str]) -> list[str]:
    return list(dict.fromkeys(urls))


def parse_ts_reader_images(page_html: str) -> list[str]:
    if "ts_reader.run" not in page_html:
        return []
    match = TS_READER_IMAGES_RE.search(page_html)
    if not match:
        return []
    try:
        items = json.loads(match.group(1))
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    urls = [str(item).strip() for item in items if isinstance(item, str)]
    return _dedupe([u for u in urls if _is_valid_page_url(u)])


def _extract_relative_series_pages(page_html: str, origin: str) -> list[str]:
    """Extract ordered chapter pages from Next.js payloads (e.g. KaynScans / ElfToon)."""
    unescaped = html_lib.unescape(page_html).replace("\\/", "/")
    found: dict[str, int] = {}
    for match in RELATIVE_SERIES_PAGE_RE.finditer(unescaped):
        rel_path = match.group(0)
        if _is_valid_page_url(rel_path):
            found[rel_path] = int(match.group(1))
    if not found:
        return []
    ordered = sorted(found.items(), key=lambda kv: (kv[1], kv[0]))
    return [urljoin(origin.rstrip("/") + "/", rel) for rel, _ in ordered]


def parse_html_chapter_images(page_html: str, page_url: str, base_url: str = "") -> list[str]:
    """Extract ordered chapter page image URLs from a reader HTML page."""
    ts_images = parse_ts_reader_images(page_html)
    if ts_images:
        return ts_images

    origin = base_url.rstrip("/") or page_url
    relative_pages = _extract_relative_series_pages(page_html, origin)
    soup = BeautifulSoup(page_html, "html.parser")
    selectors = (
        "#readerarea img",
        ".reading-content img",
        ".container-chapter-reader img",
        "div[id*='reader'] img",
        "section img",
        "main img",
        "img",
    )
    best: list[str] = []
    for selector in selectors:
        candidates: list[str] = []
        for img in soup.select(selector):
            raw = (
                img.get("data-src")
                or img.get("data-lazy-src")
                or img.get("data-original")
                or img.get("data-cfsrc")
                or img.get("src")
                or ""
            )
            raw = str(raw).strip()
            if not raw:
                continue
            full_url = urljoin(origin + "/", raw)
            if _is_valid_page_url(full_url):
                candidates.append(full_url)
        candidates = _dedupe(candidates)
        if len(candidates) >= 2:
            best = candidates
            break
        if len(candidates) > len(best):
            best = candidates

    if len(relative_pages) > len(best):
        return relative_pages
    if len(best) >= 2:
        return best

    # Fallback: embedded JSON/HTML-entity-encoded page lists (e.g. Asura Astro props)
    unescaped = html_lib.unescape(page_html).replace("\\/", "/")
    embedded = _dedupe(
        [u for u in CHAPTER_ASSET_URL_RE.findall(unescaped) if _is_valid_page_url(u)]
    )
    if len(embedded) > len(best):
        return embedded
    return best


async def extract_chapter_images(
    fetcher: Fetcher,
    source_name: str,
    chapter_url: str,
    base_url: str = "",
) -> list[str]:
    if source_name == "mangadex":
        match = MANGADEX_UUID_RE.search(chapter_url)
        if not match:
            raise DownloadError("شناسه چپتر MangaDex پیدا نشد.")
        chapter_id = match.group(0)
        try:
            payload = await fetcher.get_json(f"{MANGADEX_API_BASE}/at-home/server/{chapter_id}")
        except FetchError as exc:
            raise DownloadError(f"دریافت لیست صفحات از MangaDex ناموفق بود: {exc}") from exc
        server = str(payload.get("baseUrl") or "").rstrip("/")
        chapter_data = payload.get("chapter") or {}
        ch_hash = str(chapter_data.get("hash") or "")
        files = chapter_data.get("data") or chapter_data.get("dataSaver") or []
        quality = "data" if chapter_data.get("data") else "data-saver"
        if not server or not ch_hash or not files:
            raise DownloadError("این چپتر روی MangaDex صفحه‌ای برای دانلود ندارد.")
        return [f"{server}/{quality}/{ch_hash}/{name}" for name in files]

    headers = {"Referer": base_url.rstrip("/") + "/"} if base_url else None
    try:
        page_html = await fetcher.get_text(chapter_url, headers=headers)
    except FetchError as exc:
        raise DownloadError(f"باز کردن صفحه چپتر ناموفق بود: {exc}") from exc

    images = parse_html_chapter_images(page_html, chapter_url, base_url=base_url)
    if not images:
        raise DownloadError(
            "تصویری تو صفحه این چپتر پیدا نشد (ممکنه چپتر قفل/پولی باشه یا با جاوااسکریپت لود بشه)."
        )
    return images


def _guess_extension(url: str, content_type: str) -> str:
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in _CONTENT_TYPE_EXT:
        return _CONTENT_TYPE_EXT[mime]
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix in {".jpg", ".jpeg", ".png", ".webp", ".avif"}:
        return ".jpg" if suffix == ".jpeg" else suffix
    return ".jpg"


def _write_zip_parts(
    pages: list[tuple[str, bytes]],
    out_dir: Path,
    base_name: str,
    max_bytes: int,
) -> list[tuple[str, Path]]:
    if not pages:
        return []
    total_size = sum(len(data) for _, data in pages)
    if total_size <= max_bytes:
        filename = f"{base_name}.zip"
        zip_path = out_dir / filename
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for arc_name, data in pages:
                zf.writestr(arc_name, data)
        return [(filename, zip_path)]

    # Split into multiple ZIP parts to stay within Telegram Bot API upload limits.
    buckets: list[list[tuple[str, bytes]]] = []
    current: list[tuple[str, bytes]] = []
    current_size = 0
    # Leave small ZIP header overhead per entry.
    effective_limit = max(1024, max_bytes - 256 * 1024)
    for item in pages:
        item_size = len(item[1]) + 128
        if current and current_size + item_size > effective_limit:
            buckets.append(current)
            current = []
            current_size = 0
        current.append(item)
        current_size += item_size
    if current:
        buckets.append(current)

    parts: list[tuple[str, Path]] = []
    for idx, bucket in enumerate(buckets, start=1):
        filename = f"{base_name}_Part{idx}.zip"
        zip_path = out_dir / filename
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for arc_name, data in bucket:
                zf.writestr(arc_name, data)
        parts.append((filename, zip_path))
    return parts


async def download_chapter_zip(
    fetcher: Fetcher,
    source_name: str,
    chapter_url: str,
    series_title: str,
    chapter_label: str,
    *,
    base_url: str = "",
    concurrency: int = 4,
    max_zip_bytes: int = DEFAULT_MAX_ZIP_BYTES,
) -> tuple[Path, list[tuple[str, Path]], int]:
    """Download a chapter's images and pack them into ZIP file(s) inside a temp directory.

    Returns (temp_dir, list_of_(filename, path), page_count). Caller MUST remove temp_dir.
    """
    images = await extract_chapter_images(fetcher, source_name, chapter_url, base_url=base_url)
    referer = (base_url.rstrip("/") + "/") if base_url else chapter_url
    headers = {"Referer": referer} if source_name != "mangadex" else None

    semaphore = asyncio.Semaphore(max(1, concurrency))
    results: list[tuple[int, str, bytes] | None] = [None] * len(images)

    async def fetch_one(index: int, url: str) -> None:
        async with semaphore:
            try:
                data, content_type = await fetcher.get_bytes(url, headers=headers)
            except FetchError as exc:
                logger.warning("دانلود صفحه %s (%s) ناموفق بود: %s", index + 1, url, exc)
                return
            if not data:
                return
            ext = _guess_extension(url, content_type)
            results[index] = (index + 1, f"{index + 1:03d}{ext}", data)

    await asyncio.gather(*(fetch_one(i, u) for i, u in enumerate(images)))
    pages = [(arc_name, data) for item in results if item is not None for _, arc_name, data in [item]]
    if not pages:
        raise DownloadError("دانلود تصاویر این چپتر ناموفق بود (ممکنه سرور بلاک کرده باشه).")

    temp_dir = Path(tempfile.mkdtemp(prefix="manhwa_zip_"))
    base_name = safe_zip_base_name(series_title, chapter_label)
    parts = _write_zip_parts(pages, temp_dir, base_name, max_zip_bytes)
    return temp_dir, parts, len(pages)
