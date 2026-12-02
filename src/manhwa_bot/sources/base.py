from __future__ import annotations

from abc import ABC, abstractmethod

from manhwa_bot.http import Fetcher
from manhwa_bot.models import Chapter, Series


class Source(ABC):
    """A site the bot can read chapter lists from.

    Every source answers three questions: what is new site-wide, what chapters a
    given series has, and which series a user-supplied id/URL refers to.
    """

    name: str = "base"

    def __init__(self, fetcher: Fetcher) -> None:
        self.fetcher = fetcher

    @abstractmethod
    async def latest_chapters(self) -> list[Chapter]:
        """Newest chapters across the whole site, newest first."""

    @abstractmethod
    async def series_chapters(self, series_id: str) -> list[Chapter]:
        """Chapters of one series, newest first."""

    @abstractmethod
    async def resolve_series(self, reference: str) -> Series:
        """Turn an id or URL supplied by a user into a known series."""
