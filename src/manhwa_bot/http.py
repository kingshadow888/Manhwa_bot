from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 ManhwaBot/0.1"
)


class FetchError(RuntimeError):
    """Raised when a page or API call cannot be fetched after all retries."""


class Fetcher:
    def __init__(
        self,
        *,
        timeout: float = 20.0,
        retries: int = 3,
        user_agent: str = USER_AGENT,
    ) -> None:
        self.retries = max(1, retries)
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": user_agent,
                "Accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            },
        )

    async def get_text(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> str:
        response = await self._request(url, params, headers)
        return response.text

    async def get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        response = await self._request(url, params, headers)
        try:
            return response.json()
        except ValueError as exc:
            raise FetchError(f"پاسخ JSON نامعتبر از {url}") from exc

    async def get_bytes(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[bytes, str]:
        response = await self._request(url, params, headers)
        content_type = response.headers.get("content-type", "")
        return response.content, content_type

    async def _request(
        self,
        url: str,
        params: dict[str, Any] | None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                response = await self._client.get(url, params=params, headers=headers)
                if response.status_code >= 500 or response.status_code == 429:
                    raise httpx.HTTPStatusError(
                        f"HTTP {response.status_code} از {url}",
                        request=response.request,
                        response=response,
                    )
                if response.status_code >= 400:
                    raise FetchError(f"HTTP {response.status_code} از {url}")
                return response
            except httpx.HTTPError as exc:
                last_error = exc
                logger.warning("دریافت %s تلاش %s ناموفق: %s", url, attempt, exc)
                if attempt < self.retries:
                    await asyncio.sleep(min(2 ** attempt, 8))
        raise FetchError(f"دریافت {url} ناموفق بود: {last_error}")

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Fetcher:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()
