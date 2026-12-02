"""Manual checks from the terminal, without starting the Telegram bot."""

from __future__ import annotations

import argparse
import asyncio
import logging

from manhwa_bot.config import load_settings
from manhwa_bot.engine import UpdateEngine
from manhwa_bot.http import Fetcher
from manhwa_bot.sources import build_sources
from manhwa_bot.storage import StateStore


async def run_latest(source_names: list[str]) -> int:
    settings = load_settings()
    fetcher = Fetcher(timeout=settings.http_timeout, retries=settings.http_retries)
    sources = build_sources(
        fetcher,
        settings.sites_path,
        mangadex_lang=settings.mangadex_lang,
        max_chapters=settings.max_chapters_per_series,
    )
    exit_code = 0
    try:
        for name in source_names:
            source = sources.get(name)
            if source is None:
                print(f"[{name}] منبع فعال نیست. منابع: {', '.join(sorted(sources))}")
                exit_code = 1
                continue
            try:
                chapters = await source.latest_chapters()
            except Exception as exc:
                print(f"[{name}] خطا: {exc}")
                exit_code = 1
                continue
            print(f"[{name}] {len(chapters)} چپتر")
            for chapter in chapters[:5]:
                print(
                    f"  - {chapter.series_title} | چپتر {chapter.chapter_label} | {chapter.url}"
                )
    finally:
        await fetcher.close()
    return exit_code


async def run_check() -> int:
    settings = load_settings()
    fetcher = Fetcher(timeout=settings.http_timeout, retries=settings.http_retries)
    sources = build_sources(
        fetcher,
        settings.sites_path,
        mangadex_lang=settings.mangadex_lang,
        max_chapters=settings.max_chapters_per_series,
    )
    storage = StateStore(settings.state_path)
    engine = UpdateEngine(storage, sources, settings)
    try:
        report = await engine.check()
    finally:
        await fetcher.close()
    print(f"بررسی شد: {report.series_checked} منبع/سری")
    print(f"اعلان‌ها: {len(report.notifications)}")
    for error in report.errors:
        print(f"  خطا: {error}")
    for notification in report.notifications:
        tag = "[کار جدید] " if notification.is_new_series else ""
        print(f"  چت {notification.chat_id}: {tag}{notification.series_title}")
        for chapter in notification.chapters:
            print(f"    - چپتر {chapter.chapter_label} — {chapter.url}")
    return 0 if not report.errors else 1


def main(argv: list[str] | None = None) -> None:
    settings = load_settings()
    logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO))

    parser = argparse.ArgumentParser(prog="manhwa-cli")
    sub = parser.add_subparsers(dest="command", required=True)
    latest = sub.add_parser("latest", help="تازه‌ترین چپترهای منابع")
    latest.add_argument("sources", nargs="*", help="نام منابع؛ پیش‌فرض همه")
    sub.add_parser("check", help="یک بار بررسی و ثبت وضعیت")
    args = parser.parse_args(argv)

    if args.command == "latest":
        names = args.sources or list(settings.feed_sources)
        raise SystemExit(asyncio.run(run_latest(names)))
    raise SystemExit(asyncio.run(run_check()))


if __name__ == "__main__":
    main()
