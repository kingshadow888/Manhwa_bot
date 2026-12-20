from __future__ import annotations

import json
import logging
from pathlib import Path

from manhwa_bot.http import Fetcher
from manhwa_bot.sources.base import Source
from manhwa_bot.sources.generic import GenericSiteSource
from manhwa_bot.sources.html_site import CssSiteSource, SiteConfig
from manhwa_bot.sources.mangadex import MangaDexSource

logger = logging.getLogger(__name__)

__all__ = [
    "CssSiteSource",
    "GenericSiteSource",
    "MangaDexSource",
    "SiteConfig",
    "Source",
    "build_sources",
    "load_site_configs",
]


def load_site_configs(path: Path) -> list[SiteConfig]:
    if not Path(path).exists():
        logger.warning("فایل تنظیمات سایت‌ها پیدا نشد: %s", path)
        return []
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.error("خواندن %s ناموفق بود: %s", path, exc)
        return []

    entries = raw.get("sites", raw) if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        logger.error("ساختار %s باید فهرستی از سایت‌ها باشد", path)
        return []

    configs: list[SiteConfig] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            config = SiteConfig.from_dict(entry)
        except ValueError as exc:
            logger.error("سایت رد شد: %s", exc)
            continue
        if config.enabled:
            configs.append(config)
    return configs


def build_sources(
    fetcher: Fetcher,
    sites_path: Path,
    *,
    mangadex_enabled: bool = True,
    mangadex_lang: str = "en",
    max_chapters: int = 100,
) -> dict[str, Source]:
    sources: dict[str, Source] = {}
    if mangadex_enabled:
        sources["mangadex"] = MangaDexSource(
            fetcher, lang=mangadex_lang, max_chapters=max_chapters
        )
    for config in load_site_configs(sites_path):
        if config.name in sources:
            logger.error("نام سایت تکراری رد شد: %s", config.name)
            continue
        sources[config.name] = CssSiteSource(fetcher, config)
    return sources
