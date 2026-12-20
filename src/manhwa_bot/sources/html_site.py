from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from manhwa_bot.models import Chapter, Series
from manhwa_bot.sources.base import Source

DEFAULT_CHAPTER_RE = r"chapter[\s\-_#]*([0-9]+(?:\.[0-9]+)?)"


@dataclass
class SiteConfig:
    name: str
    base_url: str
    latest_url: str
    list_selector: str
    chapter_regex: str = DEFAULT_CHAPTER_RE
    chapter_url_regex: str = ""
    series_url_regex: str = ""
    series_url_template: str = ""
    title_suffix: str = ""
    referer: bool = True
    warmup: bool = True
    enabled: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SiteConfig:
        required = ("name", "base_url", "latest_url", "list_selector")
        missing = [key for key in required if not data.get(key)]
        if missing:
            raise ValueError(f"تنظیم سایت ناقص است، این کلیدها لازم‌اند: {', '.join(missing)}")
        return cls(
            name=str(data["name"]).strip(),
            base_url=str(data["base_url"]).strip().rstrip("/"),
            latest_url=str(data["latest_url"]).strip(),
            list_selector=str(data["list_selector"]).strip(),
            chapter_regex=str(data.get("chapter_regex") or DEFAULT_CHAPTER_RE),
            chapter_url_regex=str(data.get("chapter_url_regex") or ""),
            series_url_regex=str(data.get("series_url_regex") or ""),
            series_url_template=str(data.get("series_url_template") or ""),
            title_suffix=str(data.get("title_suffix") or ""),
            referer=bool(data.get("referer", True)),
            warmup=bool(data.get("warmup", True)),
            enabled=bool(data.get("enabled", True)),
            extra={
                k: v
                for k, v in data.items()
                if k
                not in {
                    "name",
                    "base_url",
                    "latest_url",
                    "list_selector",
                    "chapter_regex",
                    "chapter_url_regex",
                    "series_url_regex",
                    "series_url_template",
                    "title_suffix",
                    "referer",
                    "warmup",
                    "enabled",
                }
            },
        )

    def series_url(self, slug: str) -> str:
        if self.series_url_template:
            return self.series_url_template.format(slug=slug, base=self.base_url)
        return f"{self.base_url}/series/{slug}"


def parse_chapter_number(text: str, pattern: str = DEFAULT_CHAPTER_RE) -> str:
    match = re.search(pattern, text or "", re.IGNORECASE)
    return match.group(1) if match else ""


def split_series_title(text: str, pattern: str = DEFAULT_CHAPTER_RE) -> str:
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    match = re.search(pattern, cleaned, re.IGNORECASE)
    if match:
        cleaned = cleaned[: match.start()].strip(" -–—:|")
    return cleaned


def _abs(href: str, base: str) -> str:
    return urljoin(base + "/", href.strip())


def _same_page(a: str, b: str) -> bool:
    return urlparse(a).path.rstrip("/").lower() == urlparse(b).path.rstrip("/").lower()


def _chapter_sort_key(chapter: Chapter) -> float:
    try:
        return float(chapter.chapter_label)
    except (TypeError, ValueError):
        return -1.0


class CssSiteSource(Source):
    """Chapter list scraper driven by CSS selectors from sites.json."""

    def __init__(self, fetcher, config: SiteConfig) -> None:
        super().__init__(fetcher)
        self.config = config
        self.name = config.name
        self._warmed = False

    # parsing ---------------------------------------------------------------

    def parse_chapters(
        self,
        html: str,
        page_url: str | None = None,
        series_title_override: str | None = None,
    ) -> list[Chapter]:
        page_url = page_url or self.config.latest_url
        soup = BeautifulSoup(html, "html.parser")
        page_title = series_title_override or ""
        chapters: list[Chapter] = []
        seen: set[str] = set()

        for node in soup.select(self.config.list_selector):
            href = node.get("href") if node.name == "a" else None
            if not href:
                link = node.find("a", href=True)
                href = link["href"] if link else None
            if not href:
                continue
            url = _abs(str(href), self.config.base_url)
            text = node.get_text(" ", strip=True)
            series_slug, label, from_series_card = self._identify(url, text)
            if not series_slug or not label:
                continue
            chapter_id = f"{url}#ch-{label}" if from_series_card else url
            if chapter_id in seen:
                continue
            seen.add(chapter_id)
            title = (
                self._clean_title(page_title)
                if page_title
                else self._card_title(node, series_slug, "")
            )
            chapters.append(
                Chapter(
                    source=self.name,
                    series_id=series_slug,
                    series_title=title,
                    chapter_id=chapter_id,
                    chapter_label=label,
                    title="",
                    url=url,
                )
            )
        return chapters

    def _identify(self, url: str, text: str) -> tuple[str, str, bool]:
        if self.config.chapter_url_regex:
            match = re.search(self.config.chapter_url_regex, url)
            if match:
                groups = match.groupdict()
                slug = groups.get("slug") or groups.get("series") or ""
                raw = groups.get("chapter") or ""
                label = parse_chapter_number(raw, self.config.chapter_regex) or raw
                if slug and label:
                    return slug, label, False
        if self.config.series_url_regex:
            match = re.search(self.config.series_url_regex, url)
            if match:
                groups = match.groupdict()
                slug = groups.get("slug") or groups.get("series") or ""
                label = parse_chapter_number(text, self.config.chapter_regex)
                if slug and label:
                    return slug, label, True
        label = parse_chapter_number(text, self.config.chapter_regex)
        if not label:
            return "", "", False
        parts = [part for part in url.split("/") if part]
        slug = ""
        for index, part in enumerate(parts):
            if re.search(self.config.chapter_regex, part, re.IGNORECASE):
                slug = parts[index - 1] if index > 0 else ""
                break
        return slug, label, False

    @classmethod
    def _page_title(cls, soup: BeautifulSoup) -> str:
        for node in soup.find_all("h1"):
            if node.find_parent("noscript") is not None:
                continue
            text = re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip()
            if text and text.lower() not in cls._GENERIC_ANCHOR_TEXTS:
                return text
        og = soup.find("meta", property="og:title")
        if og and og.get("content"):
            text = re.sub(r"\s+", " ", str(og["content"])).strip()
            if text and text.lower() not in cls._GENERIC_ANCHOR_TEXTS:
                return text
        if soup.title and soup.title.string:
            return soup.title.string
        return ""

    _SCRIPT_CHAPTER_RE = re.compile(
        r'slug\s*:\s*["\'](chapter-([0-9]+(?:\.[0-9]+)?))["\']\s*,\s*number\s*:\s*([0-9]+(?:\.[0-9]+)?)',
        re.IGNORECASE,
    )

    _GENERIC_ANCHOR_TEXTS = frozenset(
        {
            "all chapters",
            "read more",
            "start reading",
            "read now",
            "view all",
            "read series",
            "latest",
            "first",
            "new",
            "new chapter",
            "read",
            "bookmark",
            "whatsapp",
            "facebook",
            "twitter",
            "telegram",
            "pinterest",
            "log in to comment",
            "login to comment",
            "display info",
            "info",
            "back",
        }
    )
    _IGNORED_ANCHOR_URL_PARTS = (
        "/chapter/",
        "/chapter-",
        "-chapter-",
        "/reader/",
        "wp-login",
        "redirect_to=",
        "whatsapp",
        "facebook.com",
        "twitter.com",
        "t.me/",
        "reddit.com",
        "pinterest.com",
    )
    _TITLE_BADGE_PREFIX_RE = re.compile(
        r"^(?:(?:hot|new|color|pinned)\s+)*(?:\d+(?:\.\d+)?\s+)?", re.IGNORECASE
    )

    def _clean_title(self, value: str) -> str:
        title = re.sub(r"\s+", " ", value or "").strip()
        if self.config.title_suffix and self.config.title_suffix in title:
            title = title.split(self.config.title_suffix)[0]
        title = self._TITLE_BADGE_PREFIX_RE.sub("", title)
        return title.strip(" -–—|:")

    def _card_title(self, node, slug: str, page_title: str) -> str:
        base = self.config.base_url
        base_host = urlparse(base).netloc.lower()
        target_series_url = self.config.series_url(slug)
        for ancestor in list(node.parents)[:6]:
            if ancestor.name is None:
                continue
            for anchor in ancestor.find_all("a", href=True):
                anchor_url = _abs(anchor["href"], base)
                lower_url = anchor_url.lower()
                if urlparse(anchor_url).netloc.lower() != base_host:
                    continue
                if any(marker in lower_url for marker in self._IGNORED_ANCHOR_URL_PARTS):
                    continue
                if (
                    _same_page(anchor_url, target_series_url)
                    or _same_page(anchor_url, f"{base}/{slug}")
                    or anchor_url.rstrip("/").endswith(f"/{slug}")
                ):
                    raw_text = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True)).strip()
                    title_attr = re.sub(r"\s+", " ", str(anchor.get("title") or "")).strip()
                    candidate = raw_text
                    if not candidate or candidate.lower() in self._GENERIC_ANCHOR_TEXTS:
                        candidate = title_attr
                    if (
                        candidate
                        and candidate.lower() not in self._GENERIC_ANCHOR_TEXTS
                        and not re.search(self.config.chapter_regex, candidate, re.IGNORECASE)
                    ):
                        return self._clean_title(candidate)
        text = split_series_title(node.get_text(" ", strip=True), self.config.chapter_regex)
        if text and text.lower() not in self._GENERIC_ANCHOR_TEXTS:
            return self._clean_title(text)
        if page_title and len(page_title) > 2:
            return self._clean_title(page_title)
        return slug.replace("-", " ").title()

    # fetching --------------------------------------------------------------

    def _headers(self) -> dict[str, str] | None:
        if not self.config.referer:
            return None
        return {"Referer": self.config.base_url + "/"}

    async def _warm(self) -> None:
        if self._warmed or not self.config.warmup:
            return
        self._warmed = True
        try:
            await self.fetcher.get_text(self.config.base_url + "/", headers=self._headers())
        except Exception:
            self._warmed = False

    async def _fetch(self, url: str) -> str:
        await self._warm()
        return await self.fetcher.get_text(url, headers=self._headers())

    # source API ------------------------------------------------------------

    async def latest_chapters(self) -> list[Chapter]:
        html = await self._fetch(self.config.latest_url)
        return self.parse_chapters(html, self.config.latest_url)

    def _extract_script_chapters(
        self, html: str, series_id: str, title: str
    ) -> list[Chapter]:
        """Extract chapter entries embedded in JS payloads (e.g. Vortex/Hive initialChapters)."""
        if "initialChapters" not in html and "chapterStatus" not in html:
            return []
        series_base = self.config.series_url(series_id).rstrip("/")
        found: list[Chapter] = []
        seen_labels: set[str] = set()
        for slug, _slug_num, num in self._SCRIPT_CHAPTER_RE.findall(html):
            if num in seen_labels:
                continue
            seen_labels.add(num)
            url = f"{series_base}/{slug}"
            found.append(
                Chapter(
                    source=self.name,
                    series_id=series_id,
                    series_title=title,
                    chapter_id=url,
                    chapter_label=num,
                    title="",
                    url=url,
                )
            )
        return found

    async def series_chapters(self, series_id: str) -> list[Chapter]:
        url = self.config.series_url(series_id)
        html = await self._fetch(url)
        soup = BeautifulSoup(html, "html.parser")
        title = self._clean_title(self._page_title(soup)) or series_id.replace("-", " ").title()
        chapters = self.parse_chapters(html, url, series_title_override=title)
        matching = [ch for ch in chapters if ch.series_id.lower() == series_id.lower()]
        if matching:
            chapters = matching
        elif chapters:
            distinct_ids = {ch.series_id.lower() for ch in chapters}
            # Only accept unmatched chapters if the whole page clearly belongs to one redirected series
            chapters = chapters if len(distinct_ids) == 1 else []
        script_chapters = self._extract_script_chapters(html, series_id, title)
        if script_chapters:
            existing_labels = {ch.chapter_label for ch in chapters}
            existing_ids = {ch.chapter_id for ch in chapters}
            for sc in script_chapters:
                if sc.chapter_id not in existing_ids and sc.chapter_label not in existing_labels:
                    chapters.append(sc)
                    existing_ids.add(sc.chapter_id)
                    existing_labels.add(sc.chapter_label)
        return sorted(chapters, key=_chapter_sort_key, reverse=True)

    async def resolve_series(self, reference: str) -> Series:
        raw = reference.strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")
        slug = ""
        for pattern in (self.config.chapter_url_regex, self.config.series_url_regex):
            if pattern:
                match = re.search(pattern, raw)
                if match:
                    slug = match.groupdict().get("slug") or match.groupdict().get("series") or ""
                    if slug:
                        break
        if not slug:
            cleaned = raw
            if cleaned.endswith("/all-chapters"):
                cleaned = cleaned[: -len("/all-chapters")].rstrip("/")
            if "/chapter/" in cleaned:
                cleaned = cleaned.split("/chapter/")[0].rstrip("/")
            slug = cleaned.split("/")[-1]
        chapters = await self.series_chapters(slug)
        title = chapters[0].series_title if chapters else slug.replace("-", " ").title()
        return Series(
            source=self.name, series_id=slug, title=title, url=self.config.series_url(slug)
        )
