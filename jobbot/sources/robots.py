"""robots.txt для HTML-источников (раздел 3, п.4): кэш на сутки по хосту.

Нет файла (4xx) — ограничений нет. Сервер недоступен (5xx, сеть) — не ходим, пока не
сможем проверить: так безопаснее для правил площадки.
"""

from __future__ import annotations

import time
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from jobbot.sources.http import USER_AGENT, FetchError

CACHE_SECONDS = 24 * 3600
ROBOTS_AGENT = "job-bot"


class RobotsDisallowed(FetchError):
    pass


class RobotsChecker:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client
        self._cache: dict[str, tuple[float, RobotFileParser]] = {}

    async def _parser(self, base: str) -> RobotFileParser:
        cached = self._cache.get(base)
        if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
        parser = RobotFileParser()
        try:
            response = await self._client.get(f"{base}/robots.txt",
                                              headers={"User-Agent": USER_AGENT})
        except httpx.HTTPError as exc:
            raise FetchError(f"robots.txt недоступен: {exc}") from exc
        if response.status_code >= 500:
            raise FetchError(f"robots.txt: HTTP {response.status_code}")
        if response.status_code >= 400:
            parser.allow_all = True
        else:
            parser.parse(response.text.splitlines())
        self._cache[base] = (time.monotonic(), parser)
        return parser

    async def ensure_allowed(self, url: str) -> None:
        parts = urlsplit(url)
        parser = await self._parser(f"{parts.scheme}://{parts.netloc}")
        if not parser.can_fetch(ROBOTS_AGENT, url):
            raise RobotsDisallowed(f"robots.txt запрещает {parts.path}")
