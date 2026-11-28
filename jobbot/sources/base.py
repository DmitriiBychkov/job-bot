"""Единый интерфейс адаптеров источников (раздел 3, п.1)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime

import httpx

from jobbot.sources.http import HttpFetcher
from jobbot.sources.robots import RobotsChecker


@dataclass(slots=True)
class SourceQuery:
    """Поисковые параметры, которые источник может применить на своей стороне."""

    keywords: list[str] = field(default_factory=list)
    remote_only: bool = False


@dataclass(slots=True)
class RawVacancy:
    """Вакансия от источника до нормализации. Структурные поля — если источник их отдаёт."""

    source: str
    url: str
    title: str
    external_id: str | None = None
    company: str | None = None
    description: str | None = None  # может быть HTML
    published_at: datetime | None = None
    salary_from: float | None = None
    salary_to: float | None = None
    currency: str | None = None
    salary_period: str | None = None  # hour / month / year
    work_format: str | None = None  # remote / office / hybrid
    employment: str | None = None
    grade: str | None = None
    location: str | None = None
    extra_urls: list[str] = field(default_factory=list)


class BaseSource(ABC):
    name: str
    title: str
    html: bool = False  # HTML-парсер: соблюдает robots.txt (раздел 3, п.4)

    def __init__(self, http: HttpFetcher, robots: RobotsChecker | None = None) -> None:
        self.http = http
        self.robots = robots

    async def get(self, url: str, **kwargs) -> httpx.Response:
        """Запрос через лимитер источника; для HTML-источников — с проверкой robots.txt."""
        if self.html and self.robots is not None:
            await self.robots.ensure_allowed(url)
        return await self.http.get(url, **kwargs)

    @abstractmethod
    async def fetch(self, since: datetime, query: SourceQuery) -> list[RawVacancy]:
        """Вернуть вакансии, опубликованные не раньше since (UTC без tzinfo)."""
