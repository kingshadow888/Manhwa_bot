from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_float(value: str | None, default: float) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class Settings:
    bot_token: str = ""
    interval_minutes: int = 120
    check_align_hour: int | None = 0
    check_timezone: str = "Asia/Tehran"
    state_path: Path = PROJECT_ROOT / "data" / "state.json"
    sites_path: Path = PROJECT_ROOT / "sites.json"
    feed_enabled: bool = True
    feed_new_series_only: bool = True
    new_series_max_chapter: float = 10.0
    feed_sources: tuple[str, ...] = (
        "mangadex",
        "asura",
        "elftoon",
        "hivetoons",
        "rokari",
        "thunderscans",
        "mgeko",
        "kingofshojo",
        "vortexscans",
        "kaynscans",
        "rinkocomics",
    )
    mangadex_lang: str = "en"
    max_chapters_per_series: int = 100
    http_timeout: float = 20.0
    http_retries: int = 3
    request_delay: float = 1.0
    log_level: str = "INFO"

    def validate(self) -> None:
        if not self.bot_token:
            raise RuntimeError(
                "TELEGRAM_BOT_TOKEN is not set. Create a bot with @BotFather, "
                "then put the token in .env (see .env.example)."
            )


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    if env_file is not None:
        path = Path(env_file)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        if path.exists():
            load_dotenv(path, override=False)

    state_path = Path(os.getenv("STATE_PATH") or PROJECT_ROOT / "data" / "state.json")
    sites_path = Path(os.getenv("SITES_PATH") or PROJECT_ROOT / "sites.json")
    default_sources = (
        "mangadex,asura,elftoon,hivetoons,"
        "rokari,thunderscans,mgeko,kingofshojo,vortexscans,kaynscans,rinkocomics"
    )
    feed_sources = tuple(
        name.strip()
        for name in (os.getenv("FEED_SOURCES") or default_sources).split(",")
        if name.strip()
    )
    raw_align = os.getenv("CHECK_ALIGN_HOUR")
    if raw_align is not None and raw_align.strip() in {"-1", "none", "off", "false"}:
        check_align_hour: int | None = None
    elif raw_align is None or not raw_align.strip():
        check_align_hour = 0
    else:
        check_align_hour = _as_int(raw_align, 0) % 24

    return Settings(
        bot_token=(os.getenv("TELEGRAM_BOT_TOKEN") or "").strip(),
        interval_minutes=max(1, _as_int(os.getenv("CHECK_INTERVAL_MINUTES"), 120)),
        check_align_hour=check_align_hour,
        check_timezone=(os.getenv("CHECK_TIMEZONE") or "Asia/Tehran").strip(),
        state_path=state_path,
        sites_path=sites_path,
        feed_enabled=_as_bool(os.getenv("FEED_ENABLED"), True),
        feed_new_series_only=_as_bool(os.getenv("FEED_NEW_SERIES_ONLY"), True),
        new_series_max_chapter=max(1.0, _as_float(os.getenv("NEW_SERIES_MAX_CHAPTER"), 10.0)),
        feed_sources=feed_sources,
        mangadex_lang=(os.getenv("MANGADEX_LANG") or "en").strip(),
        max_chapters_per_series=max(10, _as_int(os.getenv("MAX_CHAPTERS_PER_SERIES"), 100)),
        http_timeout=_as_float(os.getenv("HTTP_TIMEOUT"), 20.0),
        http_retries=max(1, _as_int(os.getenv("HTTP_RETRIES"), 3)),
        request_delay=max(0.0, _as_float(os.getenv("REQUEST_DELAY"), 1.0)),
        log_level=(os.getenv("LOG_LEVEL") or "INFO").strip().upper(),
    )
