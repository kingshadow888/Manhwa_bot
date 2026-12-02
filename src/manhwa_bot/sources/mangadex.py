from __future__ import annotations

import re
from typing import Any

from manhwa_bot.models import Chapter, Series
from manhwa_bot.sources.base import Source

API_BASE = "https://api.mangadex.org"
READER_BASE = "https://mangadex.org"
UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


def pick_title(titles: dict[str, str] | None) -> str:
    if not titles:
        return ""
    for lang in ("en", "ja-ro", "ja", "ko", "zh"):
        if titles.get(lang):
            return titles[lang]
    return next(iter(titles.values()), "")


def parse_id(reference: str) -> str:
    match = UUID_RE.search(reference)
    if not match:
        raise ValueError(f"شناسه MangaDex پیدا نشد: {reference}")
    return match.group(0)


def parse_chapter_payload(payload: dict[str, Any]) -> list[Chapter]:
    chapters: list[Chapter] = []
    for item in payload.get("data", []):
        if item.get("type") != "chapter":
            continue
        attributes = item.get("attributes", {})
        manga_rel = next(
            (rel for rel in item.get("relationships", []) if rel.get("type") == "manga"),
            None,
        )
        if manga_rel is None:
            continue
        series_id = manga_rel["id"]
        series_title = pick_title((manga_rel.get("attributes") or {}).get("title"))
        number = (attributes.get("chapter") or "").strip()
        chapter_title = (attributes.get("title") or "").strip()
        chapters.append(
            Chapter(
                source="mangadex",
                series_id=series_id,
                series_title=series_title or f"MangaDex {series_id[:8]}",
                chapter_id=item["id"],
                chapter_label=number,
                title=chapter_title,
                url=f"{READER_BASE}/chapter/{item['id']}",
                published_at=(attributes.get("readableAt") or attributes.get("publishAt") or ""),
            )
        )
    return chapters


class MangaDexSource(Source):
    name = "mangadex"

    def __init__(self, fetcher, lang: str = "en", max_chapters: int = 100) -> None:
        super().__init__(fetcher)
        self.lang = lang
        self.max_chapters = max_chapters

    def _chapter_params(self) -> list[tuple[str, str]]:
        return [
            ("translatedLanguage[]", self.lang),
            ("includes[]", "manga"),
            ("contentRating[]", "safe"),
            ("contentRating[]", "suggestive"),
            ("contentRating[]", "erotica"),
        ]

    async def latest_chapters(self) -> list[Chapter]:
        params = [("limit", str(min(self.max_chapters, 100))), ("order[readableAt]", "desc")]
        params.extend(self._chapter_params())
        payload = await self.fetcher.get_json(f"{API_BASE}/chapter", params=params)
        return parse_chapter_payload(payload)

    async def series_chapters(self, series_id: str) -> list[Chapter]:
        params = [
            ("limit", str(min(self.max_chapters, 100))),
            ("manga", series_id),
            ("order[chapter]", "desc"),
        ]
        params.extend(self._chapter_params())
        payload = await self.fetcher.get_json(f"{API_BASE}/chapter", params=params)
        return parse_chapter_payload(payload)

    async def resolve_series(self, reference: str) -> Series:
        series_id = parse_id(reference)
        payload = await self.fetcher.get_json(
            f"{API_BASE}/manga/{series_id}", params={"includes[]": "cover_art"}
        )
        attributes = (payload.get("data") or {}).get("attributes", {})
        title = pick_title(attributes.get("title")) or attributes.get("title", {}).get(
            "en", f"MangaDex {series_id[:8]}"
        )
        return Series(
            source=self.name,
            series_id=series_id,
            title=title,
            url=f"{READER_BASE}/title/{series_id}",
        )
