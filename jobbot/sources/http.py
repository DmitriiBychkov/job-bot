"""HTTP для адаптеров: свой User-Agent, таймауты, лимит запросов, повторы 5/30/120 с."""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

from jobbot import __version__

log = logging.getLogger(__name__)

USER_AGENT = f"job-bot/{__version__} (personal job alerts)"
RETRY_DELAYS: tuple[float, ...] = (5, 30, 120)  # раздел 8: 3 повтора с экспоненциальной паузой
RETRY_STATUSES = {429, 500, 502, 503, 504}


class FetchError(Exception):
    """Источник не ответил после всех повторов."""


class HttpFetcher:
    """Клиент одного источника: не чаще rate_limit_per_min запросов в минуту."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        rate_limit_per_min: int,
        retry_delays: tuple[float, ...] = RETRY_DELAYS,
    ) -> None:
        self._client = client
        self._min_gap = 60.0 / rate_limit_per_min if rate_limit_per_min > 0 else 0.0
        self._retry_delays = retry_delays
        self._last_request = 0.0
        self._lock = asyncio.Lock()

    async def _throttle(self) -> None:
        wait = self._last_request + self._min_gap - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_request = time.monotonic()

    async def get(self, url: str, **kwargs) -> httpx.Response:
        attempts = len(self._retry_delays) + 1
        last_error: str = ""
        async with self._lock:
            for attempt in range(attempts):
                await self._throttle()
                try:
                    response = await self._client.get(url, **kwargs)
                    if response.status_code not in RETRY_STATUSES:
                        response.raise_for_status()
                        return response
                    last_error = f"HTTP {response.status_code}"
                except httpx.HTTPStatusError as exc:  # 4xx кроме 429 — повторять бессмысленно
                    raise FetchError(f"HTTP {exc.response.status_code}") from exc
                except httpx.HTTPError as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                if attempt < attempts - 1:
                    delay = self._retry_delays[attempt]
                    log.warning("%s: %s, повтор через %s с", url, last_error, delay)
                    await asyncio.sleep(delay)
        raise FetchError(last_error)


def create_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=True,
    )
