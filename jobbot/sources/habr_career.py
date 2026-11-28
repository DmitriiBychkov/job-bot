"""Хабр Карьера: RSS-лента поиска + карточка вакансии (HTML, разметка JobPosting).

Лента: https://career.habr.com/vacancies/rss?type=all&sort=date&per_page=50&page=N —
ссылка на неё есть на странице поиска, robots.txt её не запрещает. Пользовательское
соглашение допускает личное некоммерческое использование с сохранением ссылки на источник.
Закрытый API (OAuth, хранение данных запрещено правилами) не используется.

Заголовок: «Требуется «QA-инженер» (Санкт-Петербург, от 80 000 до 130 000 ₽)».
Описание: «… Полный рабочий день. Можно удалённо. Требуемые навыки: …».
Полное описание берётся из карточки (JSON-LD JobPosting) — не больше DETAIL_LIMIT
карточек за опрос, по одному запросу в 2 с.
"""

from __future__ import annotations

import email.utils
import json
import logging
import re
from datetime import UTC, datetime

import feedparser

from jobbot.pipeline.salary_text import parse_salary_text
from jobbot.sources.base import BaseSource, RawVacancy, SourceQuery
from jobbot.sources.http import FetchError

log = logging.getLogger(__name__)

RSS_URL = "https://career.habr.com/vacancies/rss?type=all&sort=date&per_page=50&page={page}"
MAX_PAGES = 10
DETAIL_LIMIT = 30

_TITLE_RE = re.compile(r"«(?P<position>.+)»(?:\s*\((?P<extra>[^()]*)\))?\s*$")
_SALARY_START = re.compile(r"(?:^|,\s*)(?=(?:от|до)\s*\d|\d)")
_LD_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
_EMPLOYMENT_LD = {"FULL_TIME": "full", "PART_TIME": "part", "CONTRACTOR": "project",
                  "TEMPORARY": "project", "INTERN": "internship"}
_CURRENCY_LD = {"RUR": "RUB", "RUB": "RUB", "USD": "USD", "EUR": "EUR", "GEL": "GEL"}
_PERIOD_LD = {"MONTH": "month", "YEAR": "year", "HOUR": "hour"}


def parse_title(title: str) -> tuple[str, str | None, str | None]:
    """→ (должность, локация, текст зарплаты)."""
    m = _TITLE_RE.search(title)
    if not m:
        return title.strip(), None, None
    position, extra = m.group("position").strip(), (m.group("extra") or "").strip()
    if not extra:
        return position, None, None
    s = _SALARY_START.search(extra)
    if s and re.search(r"\d", extra[s.start():]):
        location = extra[:s.start()].strip(" ,") or None
        return position, location, extra[s.start():].strip(" ,")
    return position, extra, None


def _employment(text: str) -> str | None:
    t = text.lower()
    if "неполный рабочий день" in t:
        return "part"
    if "полный рабочий день" in t:
        return "full"
    return None


def parse_feed(content: bytes) -> list[RawVacancy]:
    feed = feedparser.parse(content)
    result = []
    for e in feed.entries:
        link, raw_title = e.get("link"), e.get("title")
        if not link or not raw_title:
            continue
        position, location, salary_text = parse_title(raw_title)
        salary = parse_salary_text(salary_text) if salary_text else None
        description = e.get("summary") or ""
        published = None
        if e.get("published"):
            dt = email.utils.parsedate_to_datetime(e.published)
            published = dt.astimezone(UTC).replace(tzinfo=None)
        result.append(RawVacancy(
            source=HabrCareerSource.name,
            url=link,
            title=position,
            external_id=str(e.get("id") or link),
            company=(e.get("author") or "").strip() or None,
            description=description,
            published_at=published,
            salary_from=salary.salary_from if salary else None,
            salary_to=salary.salary_to if salary else None,
            currency=(salary.currency or "RUB") if salary else None,
            salary_period="month" if salary else None,
            work_format="remote" if "можно удалённо" in description.lower() else None,
            employment=_employment(description),
            location=location,
        ))
    return result


def apply_details(vacancy: RawVacancy, html: str) -> None:
    """Дополняет вакансию данными из JSON-LD карточки."""
    for block in _LD_RE.findall(html):
        try:
            ld = json.loads(block)
        except json.JSONDecodeError:
            continue
        if not isinstance(ld, dict) or ld.get("@type") != "JobPosting":
            continue
        if ld.get("description"):
            vacancy.description = ld["description"]
        vacancy.employment = _EMPLOYMENT_LD.get(ld.get("employmentType"), vacancy.employment)
        if ld.get("jobLocationType") == "TELECOMMUTE":
            vacancy.work_format = "remote"
        salary = ld.get("baseSalary") or {}
        value = salary.get("value") or {}
        if value.get("minValue") or value.get("maxValue"):
            vacancy.salary_from = value.get("minValue") or None
            vacancy.salary_to = value.get("maxValue") or None
            vacancy.currency = _CURRENCY_LD.get(salary.get("currency"), vacancy.currency)
            vacancy.salary_period = _PERIOD_LD.get(value.get("unitText"), "month")
        return


class HabrCareerSource(BaseSource):
    name = "habr_career"
    title = "Хабр Карьера"
    html = True

    async def fetch(self, since: datetime, query: SourceQuery) -> list[RawVacancy]:
        items: list[RawVacancy] = []
        for page in range(1, MAX_PAGES + 1):
            response = await self.get(RSS_URL.format(page=page))
            batch = parse_feed(response.content)
            items += batch
            if not batch or all(v.published_at and v.published_at < since for v in batch[-5:]):
                break
        fresh = [v for v in items if v.published_at is None or v.published_at >= since]
        for vacancy in fresh[:DETAIL_LIMIT]:
            try:
                apply_details(vacancy, (await self.get(vacancy.url)).text)
            except FetchError as exc:  # без карточки вакансия остаётся с описанием из ленты
                log.info("Хабр Карьера: карточка %s не получена: %s", vacancy.url, exc)
        return fresh
