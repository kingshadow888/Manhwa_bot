"""Generic auto-detecting source for manhwa/manga sites not listed in sites.json."""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from manhwa_bot.http import FetchError
from manhwa_bot.models import Chapter, Series
from manhwa_bot.sources.base import Source
from manhwa_bot.sources.html_site import _chapter_sort_key

CHAPTER_PATH_RE = re.compile(
    r"(?:/chapter[s]?/|/chapter-|[-_]chapter-|/ch[./-]|/episode[s]?[-/]|/ep[-/])([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
SCRIPT_CHAPTER_RE = re.compile(
    r'slug\s*:\s*["\'](chapter-([0-9]+(?:\.[0-9]+)?))["\']\s*,\s*number\s*:\s*([0-9]+(?:\.[0-9]+)?)',
    re.IGNORECASE,
)
STRIP_CHAPTER_URL_RE = re.compile(
    r"^(https?://[^/]+.*?)(?:/chapter[s]?/[^/?#]+|/chapter-[^/?#]+|/ch-[^/?#]+|/episode[-/][^/?#]+).*$",
    re.IGNORECASE,
)
TRAILING_SITE_SUFFIX_RE = re.compile(
    r"\s*(?:\||–|—|\s-\s)\s*(?:read\s+online|manga|manhwa|manhua|scans?|comics?|toons?|novel).*$",
    re.IGNORECASE,
)
BAD_TITLES = frozenset(
    {
        "",
        "whatsapp",
        "facebook",
        "twitter",
        "telegram",
        "pinterest",
        "log in to comment",
        "login to comment",
        "login",
        "read",
        "new",
        "latest",
        "bookmark",
        "info",
        "menu",
        "search",
        "javascript required",
        "just a moment...",
        "attention required! | cloudflare",
    }
)
IGNORED_LINK_PARTS = (
    "wp-login",
    "redirect_to=",
    "?order=",
    "#comment",
    "#respond",
    "whatsapp",
    "facebook.com",
    "twitter.com",
    "t.me/",
    "discord.",
    "reddit.com",
    "pinterest.com",
)


def normalize_url(url: str) -> str:
    cleaned = url.strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")
    parsed = urlparse(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return cleaned
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}".rstrip("/")


def is_safe_public_url(url: str) -> bool:
    """Reject non-HTTP(S), localhost, and private/loopback/link-local literal IP URLs."""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.lower().strip(".")
    if host in {"localhost"} or host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (
            ip.is_loopback
            or ip.is_private
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return True  # Let httpx report DNS/connection errors cleanly
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
            if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
                return False
        except ValueError:
            return False
    return True


def _extract_slug_from_url(url: str) -> str:
    parsed = urlparse(normalize_url(url))
    parts = [p for p in parsed.path.split("/") if p]
    skip = {"manga", "manhwa", "manhua", "comics", "comic", "series", "title", "all-chapters", "en", "read"}
    for part in reversed(parts):
        low = part.lower()
        if low in skip:
            continue
        if re.match(r"^(?:chapter|ch|ep|episode)[-_]?\d", low):
            continue
        m = re.match(r"^(.+?)[-_](?:chapter|ch)[-_][0-9]+(?:\.[0-9]+)?$", low)
        if m:
            return m.group(1)
        return low
    return parts[-1].lower() if parts else ""


def _pick_page_title(soup: BeautifulSoup, fallback_slug: str) -> str:
    candidates: list[str] = []
    for h1 in soup.find_all("h1"):
        if h1.find_parent("noscript") is not None:
            continue
        txt = re.sub(r"\s+", " ", h1.get_text(" ", strip=True)).strip()
        if txt:
            candidates.append(txt)
    og = soup.find("meta", property="og:title")
    if og and og.get("content"):
        candidates.append(re.sub(r"\s+", " ", str(og["content"])).strip())
    if soup.title and soup.title.string:
        candidates.append(re.sub(r"\s+", " ", str(soup.title.string)).strip())

    for cand in candidates:
        cleaned = TRAILING_SITE_SUFFIX_RE.sub("", cand).strip(" -–—|:")
        if cleaned and cleaned.lower() not in BAD_TITLES and "cloudflare" not in cleaned.lower():
            return cleaned
    return fallback_slug.replace("-", " ").title() or "Unknown Series"


def _candidate_series_url(url: str) -> str:
    clean = normalize_url(url)
    m = STRIP_CHAPTER_URL_RE.match(clean)
    if m:
        return m.group(1).rstrip("/")
    return clean


def parse_generic_series_chapters(
    page_html: str,
    series_url: str,
    *,
    source_name: str = "auto",
) -> tuple[str, list[Chapter]]:
    """Extract (title, chapters_desc) from an arbitrary manhwa/manga series HTML page."""
    soup = BeautifulSoup(page_html, "html.parser")
    slug = _extract_slug_from_url(series_url)
    title = _pick_page_title(soup, slug)
    parsed_series = urlparse(series_url)
    origin = f"{parsed_series.scheme}://{parsed_series.netloc}"
    series_host = parsed_series.netloc.lower().removeprefix("www.")

    matched: list[Chapter] = []
    unmatched: list[Chapter] = []
    seen_ids: set[str] = set()
    seen_labels: set[str] = set()

    for anchor in soup.select("a[href]"):
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        full_url = urljoin(origin + "/", href)
        low_url = full_url.lower()
        if any(bad in low_url for bad in IGNORED_LINK_PARTS):
            continue
        anchor_host = urlparse(full_url).netloc.lower().removeprefix("www.")
        if anchor_host != series_host:
            continue
        ch_match = CHAPTER_PATH_RE.search(urlparse(full_url).path)
        if not ch_match:
            continue
        label = ch_match.group(1)
        clean_ch_url = normalize_url(full_url)
        if clean_ch_url in seen_ids:
            continue
        seen_ids.add(clean_ch_url)
        ch = Chapter(
            source=source_name,
            series_id=series_url,
            series_title=title,
            chapter_id=clean_ch_url,
            chapter_label=label,
            title="",
            url=clean_ch_url,
        )
        ch_path_low = urlparse(clean_ch_url).path.lower()
        if slug and len(slug) >= 3 and slug in ch_path_low:
            matched.append(ch)
            seen_labels.add(label)
        else:
            unmatched.append(ch)

    chapters = list(matched)
    if not chapters and unmatched:
        # Only accept unmatched chapter links when they all belong to one consistent parent series path
        parents = {
            _candidate_series_url(ch.url) for ch in unmatched
        }
        if len(parents) == 1:
            chapters = unmatched
            seen_labels = {ch.chapter_label for ch in chapters}

    # Also support Iken/Keyo embedded script chapters (initialChapters / chapterStatus)
    if "initialChapters" in page_html or "chapterStatus" in page_html:
        base_series = series_url.rstrip("/")
        for ch_slug, _slug_num, num in SCRIPT_CHAPTER_RE.findall(page_html):
            if num in seen_labels:
                continue
            ch_url = f"{base_series}/{ch_slug}"
            if ch_url in seen_ids:
                continue
            seen_ids.add(ch_url)
            seen_labels.add(num)
            chapters.append(
                Chapter(
                    source=source_name,
                    series_id=series_url,
                    series_title=title,
                    chapter_id=ch_url,
                    chapter_label=num,
                    title="",
                    url=ch_url,
                )
            )

    # Final dedupe by numeric label preferring matched DOM links first
    by_label: dict[str, Chapter] = {}
    for ch in chapters:
        by_label.setdefault(ch.chapter_label, ch)
    result = sorted(by_label.values(), key=_chapter_sort_key, reverse=True)
    return title, result


class GenericSiteSource(Source):
    """Auto-detecting scraper for arbitrary sites not pre-configured in sites.json."""

    name = "auto"

    async def latest_chapters(self) -> list[Chapter]:
        return []

    def _headers(self, url: str) -> dict[str, str]:
        parsed = urlparse(url)
        return {"Referer": f"{parsed.scheme}://{parsed.netloc}/"}

    async def series_chapters(self, series_id: str) -> list[Chapter]:
        url = normalize_url(series_id)
        if not is_safe_public_url(url):
            raise ValueError("این آدرس قابل دسترسی نیست.")
        html = await self.fetcher.get_text(url, headers=self._headers(url))
        lower_head = html[:4000].lower()
        if "attention required! | cloudflare" in lower_head or "just a moment..." in lower_head:
            raise FetchError("این سایت پشت Cloudflare است و به‌صورت خودکار باز نمی‌شود.")
        _, chapters = parse_generic_series_chapters(html, url, source_name=self.name)
        return chapters

    async def resolve_series(self, reference: str) -> Series:
        raw_url = normalize_url(reference)
        if not is_safe_public_url(raw_url):
            raise ValueError("آدرس نامعتبر یا غیرمجاز است.")

        candidates = [raw_url]
        stripped = _candidate_series_url(raw_url)
        if stripped != raw_url:
            candidates.insert(0, stripped)

        last_error: Exception | None = None
        for candidate in candidates:
            try:
                html = await self.fetcher.get_text(candidate, headers=self._headers(candidate))
            except FetchError as exc:
                last_error = exc
                continue
            lower_head = html[:4000].lower()
            if "attention required! | cloudflare" in lower_head or "just a moment..." in lower_head:
                raise FetchError("این سایت پشت Cloudflare است و به‌صورت خودکار باز نمی‌شود.")
            title, chapters = parse_generic_series_chapters(html, candidate, source_name=self.name)
            if chapters:
                return Series(source=self.name, series_id=candidate, title=title, url=candidate)
            last_error = ValueError("لیست چپترها در این صفحه پیدا نشد (ممکنه سایت با جاوااسکریپت لود بشه).")

        if last_error:
            raise last_error
        raise ValueError("لیست چپترها در این صفحه پیدا نشد.")
