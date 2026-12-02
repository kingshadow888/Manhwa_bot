from __future__ import annotations

import re
from dataclasses import dataclass

_SPACE_RE = re.compile(r"\s+")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


def clean_text(value: str | None) -> str:
    if not value:
        return ""
    return _SPACE_RE.sub(" ", value).strip()


def first_number(value: str | None) -> str:
    if not value:
        return ""
    match = _NUMBER_RE.search(value)
    return match.group(0) if match else ""


def humanize_slug(slug: str) -> str:
    words = [word for word in re.split(r"[-_]+", slug) if word]
    if not words:
        return slug
    return " ".join(word.capitalize() for word in words)


@dataclass(frozen=True)
class Series:
    source: str
    series_id: str
    title: str
    url: str

    @property
    def key(self) -> str:
        return f"{self.source}:{self.series_id}"


@dataclass(frozen=True)
class Chapter:
    source: str
    series_id: str
    series_title: str
    chapter_id: str
    chapter_label: str
    title: str
    url: str
    published_at: str = ""

    @property
    def series_key(self) -> str:
        return f"{self.source}:{self.series_id}"

    @property
    def identity(self) -> tuple[str, str, str]:
        return (self.source, self.series_id, self.chapter_id)

    def to_dict(self) -> dict[str, str]:
        return {
            "source": self.source,
            "series_id": self.series_id,
            "series_title": self.series_title,
            "chapter_id": self.chapter_id,
            "chapter_label": self.chapter_label,
            "title": self.title,
            "url": self.url,
            "published_at": self.published_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> Chapter:
        return cls(
            source=data["source"],
            series_id=data["series_id"],
            series_title=data.get("series_title", ""),
            chapter_id=data["chapter_id"],
            chapter_label=data.get("chapter_label", ""),
            title=data.get("title", ""),
            url=data.get("url", ""),
            published_at=data.get("published_at", ""),
        )
