from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from manhwa_bot.models import Chapter

logger = logging.getLogger(__name__)

MAX_SEEN_PER_SERIES = 500
MAX_SEEN_FEED_SOURCE = 2000
MAX_DOWNLOAD_TARGETS = 500


def empty_state() -> dict[str, Any]:
    return {"version": 1, "chats": {}, "series": {}, "seen": {}, "downloads": {}}


def infer_series_url(chapter: Chapter) -> str:
    if chapter.source == "mangadex":
        return f"https://mangadex.org/title/{chapter.series_id}"
    if "/chapter/" in chapter.url:
        prefix = chapter.url.rsplit("/chapter/", 1)[0]
        if prefix.count("/") >= 3:
            return prefix
    return ""


class StateStore:
    """JSON file holding followed series, feed flags and already announced chapters."""

    def __init__(self, path: Path, *, auto_load: bool = True) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: dict[str, Any] = empty_state()
        if auto_load:
            self.load()

    def load(self) -> None:
        with self._lock:
            if not self.path.exists():
                self._data = empty_state()
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.error("خواندن %s ناموفق بود؛ با وضعیت خالی ادامه می‌دهم: %s", self.path, exc)
                self._data = empty_state()
                return
            data = empty_state()
            if isinstance(raw, dict):
                for key in data:
                    if isinstance(raw.get(key), type(data[key])):
                        data[key] = raw[key]
            self._data = data

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self._data, ensure_ascii=False, indent=2, sort_keys=True)
            handle, tmp_name = tempfile.mkstemp(
                dir=str(self.path.parent), prefix=self.path.name, suffix=".tmp"
            )
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp_name, self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
                raise

    # chats ------------------------------------------------------------------

    def chat(self, chat_id: int) -> dict[str, Any]:
        with self._lock:
            chats = self._data["chats"]
            entry = chats.get(str(chat_id))
            if not isinstance(entry, dict):
                entry = {"follows": [], "feed": False}
                chats[str(chat_id)] = entry
            entry.setdefault("follows", [])
            entry.setdefault("feed", False)
            return entry

    def register_chat(self, chat_id: int, *, default_feed: bool = True) -> bool:
        """Ensure chat exists on disk; returns True if this is a brand-new chat."""
        with self._lock:
            chats = self._data["chats"]
            key = str(chat_id)
            if isinstance(chats.get(key), dict):
                chats[key].setdefault("follows", [])
                chats[key].setdefault("feed", False)
                return False
            chats[key] = {"follows": [], "feed": bool(default_feed)}
            self.save()
            return True

    def all_chats(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {key: dict(value) for key, value in self._data["chats"].items()}

    def set_feed(self, chat_id: int, enabled: bool) -> None:
        with self._lock:
            self.chat(chat_id)["feed"] = bool(enabled)
            self.save()

    def feed_targets(self) -> list[int]:
        with self._lock:
            return [
                int(chat_id)
                for chat_id, entry in self._data["chats"].items()
                if entry.get("feed")
            ]

    # follows ----------------------------------------------------------------

    def follows(self, chat_id: int) -> list[str]:
        with self._lock:
            return list(self.chat(chat_id)["follows"])

    def add_follow(self, chat_id: int, series_key: str) -> bool:
        with self._lock:
            follows = self.chat(chat_id)["follows"]
            if series_key in follows:
                return False
            follows.append(series_key)
            self.save()
            return True

    def remove_follow(self, chat_id: int, series_key: str) -> bool:
        with self._lock:
            follows = self.chat(chat_id)["follows"]
            if series_key not in follows:
                return False
            follows.remove(series_key)
            self.save()
            return True

    def chats_following(self, series_key: str) -> list[int]:
        with self._lock:
            return [
                int(chat_id)
                for chat_id, entry in self._data["chats"].items()
                if series_key in entry.get("follows", [])
            ]

    def followed_series(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            keys: set[str] = set()
            for entry in self._data["chats"].values():
                keys.update(entry.get("follows", []))
            result: dict[str, dict[str, Any]] = {}
            for key in keys:
                result[key] = dict(self._data["series"].get(key, {}))
                result[key]["chats"] = self.chats_following(key)
            return result

    # series metadata --------------------------------------------------------

    def remember_series(self, key: str, title: str, url: str, source: str) -> None:
        with self._lock:
            info = self._data["series"].setdefault(key, {"seen": []})
            info["title"] = title or info.get("title", "")
            info["url"] = url or info.get("url", "")
            info["source"] = source or info.get("source", "")
            info.setdefault("seen", [])

    def series_info(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            info = self._data["series"].get(key)
            return dict(info) if isinstance(info, dict) else None

    # seen chapters ----------------------------------------------------------

    def seen_ids(self, series_key: str) -> set[str]:
        with self._lock:
            info = self._data["series"].get(series_key) or {}
            return set(info.get("seen", []))

    def is_new_series(self, series_key: str) -> bool:
        with self._lock:
            info = self._data["series"].get(series_key)
            return not isinstance(info, dict) or not info.get("seen")

    def mark_seen(
        self, series_key: str, chapters: list[Chapter], *, limit: int = MAX_SEEN_PER_SERIES
    ) -> None:
        with self._lock:
            info = self._data["series"].setdefault(series_key, {"seen": []})
            seen: list[str] = list(info.get("seen", []))
            existing = set(seen)
            for chapter in reversed(chapters):
                if chapter.chapter_id not in existing:
                    seen.insert(0, chapter.chapter_id)
                    existing.add(chapter.chapter_id)
            info["seen"] = seen[:limit]
            if chapters:
                newest = chapters[0]
                existing_title = str(info.get("title", "")).strip()
                new_title = (newest.series_title or "").strip()
                if new_title and new_title.lower() not in {
                    "whatsapp",
                    "facebook",
                    "twitter",
                    "telegram",
                    "pinterest",
                    "new",
                    "read",
                    "latest",
                    "info",
                    "bookmark",
                    "javascript required",
                }:
                    info["title"] = new_title
                elif not existing_title:
                    info["title"] = new_title
                info["last"] = newest.chapter_label or info.get("last", "")
                if not info.get("url"):
                    inferred = infer_series_url(newest)
                    if inferred:
                        info["url"] = inferred
                info["source"] = newest.source
            self.save()

    # feed bookkeeping -------------------------------------------------------

    def feed_seen(self, source: str) -> list[str]:
        with self._lock:
            entry = self._data["seen"].get(source)
            return list(entry) if isinstance(entry, list) else []

    def mark_feed_seen(
        self, source: str, chapters: list[Chapter], *, limit: int = MAX_SEEN_FEED_SOURCE
    ) -> None:
        with self._lock:
            seen = self.feed_seen(source)
            existing = set(seen)
            for chapter in reversed(chapters):
                if chapter.chapter_id not in existing:
                    seen.insert(0, chapter.chapter_id)
                    existing.add(chapter.chapter_id)
            self._data["seen"][source] = seen[:limit]
            self.save()

    # download button targets ------------------------------------------------

    def save_download(
        self,
        token: str,
        payload: dict[str, str],
        *,
        limit: int = MAX_DOWNLOAD_TARGETS,
    ) -> None:
        with self._lock:
            downloads = self._data.setdefault("downloads", {})
            downloads.pop(token, None)
            downloads[token] = dict(payload)
            while len(downloads) > limit:
                oldest = next(iter(downloads))
                downloads.pop(oldest, None)
            self.save()

    def get_download(self, token: str) -> dict[str, str] | None:
        with self._lock:
            entry = self._data.get("downloads", {}).get(token)
            return dict(entry) if isinstance(entry, dict) else None

    # generic persisted action payloads (e.g. search-follow buttons) ---------

    def save_action(
        self,
        token: str,
        payload: dict[str, str],
        *,
        limit: int = MAX_DOWNLOAD_TARGETS,
    ) -> None:
        with self._lock:
            actions = self._data.setdefault("actions", {})
            actions.pop(token, None)
            actions[token] = dict(payload)
            while len(actions) > limit:
                oldest = next(iter(actions))
                actions.pop(oldest, None)
            self.save()

    def get_action(self, token: str) -> dict[str, str] | None:
        with self._lock:
            entry = self._data.get("actions", {}).get(token)
            return dict(entry) if isinstance(entry, dict) else None
