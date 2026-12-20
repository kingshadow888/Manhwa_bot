"""Fallback search across manhwa/manhua-friendly sites and MangaDex (ko/zh)."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from urllib.parse import quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup

from manhwa_bot.http import Fetcher
from manhwa_bot.sources.mangadex import API_BASE as MANGADEX_API_BASE
from manhwa_bot.sources.mangadex import READER_BASE as MANGADEX_READER_BASE
from manhwa_bot.sources.mangadex import pick_title

logger = logging.getLogger(__name__)

# Verified HTTP `?s=` search endpoints on our active manhwa/manhua sites.
WP_SEARCH_SITES: dict[str, tuple[str, str]] = {
    "rokari": ("https://rokaricomics.com", "a[href*='/manga/']"),
    "kingofshojo": ("https://kingofshojo.com", "a[href*='/manga/']"),
    "thunderscans": ("https://en-thunderscans.com", "a[href*='/comics/']"),
    "rinkocomics": ("https://rinkocomics.com", "a[href*='/comic/']"),
}

_SKIP_SEGMENTS = frozenset(
    {
        "title",
        "titles",
        "manga",
        "manhwa",
        "manhua",
        "comic",
        "comics",
        "series",
        "read",
        "reader",
        "chapter",
        "chapters",
        "all-chapters",
        "en",
        "home",
    }
)
_NOISE_PREFIX_RE = re.compile(r"^(?:(?:color|hot|new|ch\.?\s*\d+(?:\.\d+)?|\d+(?:\.\d+)?)\s+)+", re.I)
_TRAILING_CH_RE = re.compile(r"\s+(?:chapter|ch\.?)\s*\d+(?:\.\d+)?.*$", re.I)
_HEX_TOKEN_RE = re.compile(r"^(?=[a-z0-9]*\d)(?=[a-z0-9]*[a-z])[a-z0-9]{4,10}$", re.I)
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
_STOPWORDS = frozenset({"the", "of", "in", "a", "an", "to", "and", "is", "on", "for", "my", "i"})


_CHAPTER_SEG_RE = re.compile(
    r"^(?:\d+[-_])?(?:chapter|ch|ep|episode)[-_]?([0-9]+(?:\.[0-9]+)?)(?:$|[-_])",
    re.IGNORECASE,
)
_INLINE_CHAPTER_RE = re.compile(
    r"(?:^|[-_/])(?:chapter|ch|ep|episode)[-_]?([0-9]+(?:\.[0-9]+)?)(?:$|[-_/?#])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SearchResult:
    source: str
    title: str
    url: str
    is_manhwa_site: bool = True
    score: float = 0.0


@dataclass(frozen=True)
class ChapterMatch:
    source: str
    series_title: str
    series_url: str
    chapter_url: str
    chapter_label: str
    exact_match: bool = False


def extract_chapter_number_from_url(url: str) -> str | None:
    """Extract chapter number from a chapter URL (including Comix-style /12345-chapter-45)."""
    path = urlparse(url.strip()).path
    match = _INLINE_CHAPTER_RE.search(path)
    if match:
        return match.group(1)
    return None


def extract_title_query_from_url(url: str) -> str:
    """Turn a manhwa/manga URL into a clean search query string."""
    parsed = urlparse(url.strip())
    parts = [p for p in parsed.path.split("/") if p]
    raw_slug = ""
    for part in reversed(parts):
        low = part.lower()
        if low in _SKIP_SEGMENTS:
            continue
        if _UUID_RE.fullmatch(low):
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?", low):
            continue
        if _CHAPTER_SEG_RE.match(low):
            continue
        raw_slug = part
        break
    if not raw_slug:
        return ""

    # Remove trailing -chapter-123
    raw_slug = re.sub(r"[-_](?:chapter|ch|ep)[-_]\d+(?:\.\d+)?$", "", raw_slug, flags=re.I)
    tokens = [tok for tok in re.split(r"[-_]+", raw_slug) if tok]
    # Trim short random ID prefix/suffix common on aggregators (e.g. comix `2e7k-title` or asura `title-a2cee785`)
    if len(tokens) >= 2 and _HEX_TOKEN_RE.fullmatch(tokens[0]):
        tokens = tokens[1:]
    if len(tokens) >= 2 and _HEX_TOKEN_RE.fullmatch(tokens[-1]):
        tokens = tokens[:-1]
    query = " ".join(tokens[:7]).strip()
    return query[:64] if len(query) >= 3 else ""


def _query_score(query: str, title: str) -> float:
    q_words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) >= 2]
    t_words = set(re.findall(r"[a-z0-9]+", title.lower()))
    if not q_words or not t_words:
        return 0.0
    hits = sum(1 for w in q_words if w in t_words)
    if hits == 0:
        return 0.0
    meaningful_q = [w for w in q_words if w not in _STOPWORDS] or q_words
    meaningful_hits = sum(1 for w in meaningful_q if w in t_words)
    if meaningful_hits == 0:
        return 0.0
    ratio = hits / len(q_words)
    exact_bonus = 0.35 if query.lower() in title.lower() else 0.0
    return ratio + (meaningful_hits / len(meaningful_q)) * 0.5 + exact_bonus


def _clean_result_title(raw: str) -> str:
    text = re.sub(r"\s+", " ", raw or "").strip()
    text = _NOISE_PREFIX_RE.sub("", text)
    text = _TRAILING_CH_RE.sub("", text)
    return text.strip(" -–—|:")


def _is_series_link(url: str, base_url: str) -> bool:
    if "?" in url or "#" in url:
        return False
    low = url.lower()
    if any(k in low for k in ("chapter", "genre", "bookmark", "login", "privacy", "terms")):
        return False
    path = urlparse(url).path.strip("/")
    base_path = urlparse(base_url).path.strip("/")
    if not path or path == base_path:
        return False
    return "/" in path


async def _search_wp_site(
    fetcher: Fetcher,
    site_name: str,
    base_url: str,
    selector: str,
    query: str,
    limit: int,
) -> list[SearchResult]:
    search_url = f"{base_url.rstrip('/')}/?s={quote_plus(query)}"
    try:
        page_html = await fetcher.get_text(search_url, headers={"Referer": base_url + "/"})
    except Exception as exc:
        logger.debug("جستجو در %s ناموفق بود: %s", site_name, exc)
        return []
    soup = BeautifulSoup(page_html, "html.parser")
    seen_urls: set[str] = set()
    candidates: list[SearchResult] = []
    for anchor in soup.select(selector):
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        full_url = urljoin(base_url + "/", href).rstrip("/") + "/"
        if full_url in seen_urls or not _is_series_link(full_url, base_url):
            continue
        seen_urls.add(full_url)
        raw_title = str(anchor.get("title") or "").strip() or anchor.get_text(" ", strip=True)
        title = _clean_result_title(raw_title)
        if not title or len(title) < 2:
            continue
        score = _query_score(query, title)
        if score <= 0:
            continue
        candidates.append(
            SearchResult(source=site_name, title=title, url=full_url, is_manhwa_site=True, score=score)
        )
    candidates.sort(key=lambda r: r.score, reverse=True)
    return candidates[:limit]


async def _search_mangadex(
    fetcher: Fetcher,
    query: str,
    limit: int,
) -> list[SearchResult]:
    # Prefer manhwa (ko) and manhua (zh / zh-hk) first on MangaDex!
    params = [
        ("title", query),
        ("limit", str(max(limit, 5))),
        ("originalLanguage[]", "ko"),
        ("originalLanguage[]", "zh"),
        ("originalLanguage[]", "zh-hk"),
        ("order[relevance]", "desc"),
    ]
    try:
        payload = await fetcher.get_json(f"{MANGADEX_API_BASE}/manga", params=params)
    except Exception as exc:
        logger.debug("جستجو در MangaDex ناموفق بود: %s", exc)
        return []
    results: list[SearchResult] = []
    for item in payload.get("data", []):
        manga_id = item.get("id")
        if not manga_id:
            continue
        attrs = item.get("attributes") or {}
        title = pick_title(attrs.get("title")) or query
        score = _query_score(query, title)
        if score <= 0:
            continue
        orig_lang = str(attrs.get("originalLanguage") or "").lower()
        results.append(
            SearchResult(
                source="mangadex",
                title=title,
                url=f"{MANGADEX_READER_BASE}/title/{manga_id}",
                is_manhwa_site=orig_lang in {"ko", "zh", "zh-hk"},
                score=score,
            )
        )
    results.sort(key=lambda r: r.score, reverse=True)
    return results[:limit]


async def search_alternatives(
    fetcher: Fetcher,
    query: str,
    enabled_sources: set[str] | None = None,
    *,
    limit_per_site: int = 2,
    max_total: int = 6,
) -> list[SearchResult]:
    """Search manhwa/manhua sites and MangaDex (ko/zh) for matching series."""
    clean_query = query.strip()
    if len(clean_query) < 3:
        return []

    tasks = []
    for site_name, (base_url, selector) in WP_SEARCH_SITES.items():
        if enabled_sources is not None and site_name not in enabled_sources:
            continue
        tasks.append(_search_wp_site(fetcher, site_name, base_url, selector, clean_query, limit_per_site))
    if enabled_sources is None or "mangadex" in enabled_sources:
        tasks.append(_search_mangadex(fetcher, clean_query, limit_per_site))

    if not tasks:
        return []
    groups = await asyncio.gather(*tasks, return_exceptions=True)
    combined: list[SearchResult] = []
    for group in groups:
        if isinstance(group, list):
            combined.extend(group)
    # Rank by relevance score, slightly favoring dedicated manhwa/manhua sites
    combined.sort(
        key=lambda r: (r.score + (0.05 if r.source != "mangadex" else 0.0)),
        reverse=True,
    )
    return combined[:max_total]


def _as_float(label: str) -> float | None:
    try:
        return float((label or "").strip())
    except ValueError:
        return None


async def find_chapter_matches(
    fetcher: Fetcher,
    sources: dict,
    query: str,
    target_chapter: str | None = None,
    enabled_sources: set[str] | None = None,
    *,
    max_candidates: int = 5,
) -> list[ChapterMatch]:
    """Search open manhwa/manhua sites + MangaDex (ko/zh) and resolve matching chapter URLs."""
    candidates = await search_alternatives(
        fetcher,
        query,
        enabled_sources=enabled_sources,
        limit_per_site=2,
        max_total=max_candidates,
    )
    if not candidates:
        return []

    target_num = _as_float(target_chapter) if target_chapter else None
    semaphore = asyncio.Semaphore(3)

    async def inspect(item: SearchResult) -> ChapterMatch | None:
        source = sources.get(item.source)
        if source is None:
            return None
        async with semaphore:
            try:
                series = await source.resolve_series(item.url)
                chapters = await source.series_chapters(series.series_id)
            except Exception as exc:
                logger.debug("بررسی جایگزین %s (%s) ناموفق بود: %s", item.source, item.url, exc)
                return None
        if not chapters:
            return None
        chosen = None
        exact = False
        if target_num is not None:
            for ch in chapters:
                ch_num = _as_float(ch.chapter_label)
                if ch_num is not None and abs(ch_num - target_num) < 1e-6:
                    chosen = ch
                    exact = True
                    break
        if chosen is None:
            if target_num is not None:
                return None
            chosen = chapters[0]
        return ChapterMatch(
            source=item.source,
            series_title=series.title or chosen.series_title or item.title,
            series_url=series.url or item.url,
            chapter_url=chosen.url,
            chapter_label=chosen.chapter_label or (target_chapter or "?"),
            exact_match=exact,
        )

    raw_matches = await asyncio.gather(*(inspect(c) for c in candidates), return_exceptions=True)
    matches = [m for m in raw_matches if isinstance(m, ChapterMatch)]
    matches.sort(
        key=lambda m: (m.exact_match, m.source != "mangadex"),
        reverse=True,
    )
    return matches
