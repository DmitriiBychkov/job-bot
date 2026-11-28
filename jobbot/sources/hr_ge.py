"""hr.ge: HTML-страница поиска https://www.hr.ge/search-posting.

Сайт отдаёт страницу с уже встроенными данными (Angular, <script id="ng-state">):
это 100 последних вакансий. Полное описание, зарплата и формат работы — на странице
вакансии https://www.hr.ge/announcement/<id> (тоже ng-state); их берём не больше
DETAIL_LIMIT за опрос, по одному запросу в 2 с. robots.txt разрешает всё
(«Allow: /»). Внутренний API сайта напрямую не используется.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from jobbot.pipeline.extract import grade_from_years
from jobbot.sources.base import BaseSource, RawVacancy, SourceQuery
from jobbot.sources.http import FetchError

log = logging.getLogger(__name__)

LIST_URL = "https://www.hr.ge/search-posting"
DETAIL_URL = "https://www.hr.ge/announcement/{id}"
DETAIL_LIMIT = 30
SITE_TZ = ZoneInfo("Asia/Tbilisi")  # даты на сайте — местное время без зоны

_STATE_RE = re.compile(r'<script id="ng-state" type="application/json">(.*?)</script>', re.S)
_CURRENCY = {"GEL": "GEL", "USD": "USD", "EUR": "EUR", "₾": "GEL", "$": "USD", "€": "EUR",
             "ლარი": "GEL"}
# employmentFormTypeName: «ოფისიდან/სამუშაო ადგილიდან» — из офиса
_FORMAT_WORDS = (("ჰიბრიდ", "hybrid"), ("დისტანციურ", "remote"), ("სახლიდან", "remote"),
                 ("ოფისიდან", "office"))


def extract_state(html: str) -> dict:
    m = _STATE_RE.search(html)
    if not m:
        raise ValueError("на странице hr.ge нет ng-state — вёрстка изменилась")
    return json.loads(m.group(1))


def _find(state: dict, url_pattern: str) -> dict | None:
    rx = re.compile(url_pattern)
    for value in state.values():
        if isinstance(value, dict) and rx.search(str(value.get("u", ""))):
            return (value.get("b") or {}).get("data")
    return None


def _local_to_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SITE_TZ)
    return dt.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def parse_list(html: str) -> list[RawVacancy]:
    data = _find(extract_state(html), r"/announcement-search")
    if data is None:
        raise ValueError("в ng-state hr.ge нет результатов поиска")
    result = []
    for item in (data.get("announcements") or {}).get("items") or []:
        aid, title = item.get("announcementId"), item.get("title")
        if not aid or not title:
            continue
        result.append(RawVacancy(
            source=HrGeSource.name,
            url=DETAIL_URL.format(id=aid),
            title=title,
            external_id=str(aid),
            company=None if item.get("isAnonymous") else (item.get("customerName") or None),
            published_at=_local_to_utc(item.get("publishDate")),
            work_format="remote" if item.get("isWorkFromHome") else None,
            location=", ".join(item.get("locations") or []) or None,
        ))
    return result


def apply_details(vacancy: RawVacancy, html: str) -> None:
    data = _find(extract_state(html), r"/announcement/\d+$")
    a = (data or {}).get("announcement")
    if not a:
        return
    vacancy.description = a.get("description") or vacancy.description
    if a.get("showSalary") and (a.get("salaryFrom") or a.get("salaryTo")):
        vacancy.salary_from = a.get("salaryFrom") or None
        vacancy.salary_to = a.get("salaryTo") or None
        vacancy.currency = _CURRENCY.get((a.get("currencySymbolName") or "").strip()) or \
            _CURRENCY.get((a.get("currencySymbol") or "").strip()) or "GEL"
        vacancy.salary_period = "month"
    form = a.get("employmentFormTypeName") or ""
    if a.get("isWorkFromHome"):
        vacancy.work_format = "remote"
    else:
        for word, fmt in _FORMAT_WORDS:
            if word in form:
                vacancy.work_format = fmt
                break
    years = a.get("workExperienceFrom")
    if isinstance(years, (int, float)) and years > 0:
        vacancy.grade = grade_from_years(float(years))


class HrGeSource(BaseSource):
    name = "hr_ge"
    title = "hr.ge"
    html = True

    async def fetch(self, since: datetime, query: SourceQuery) -> list[RawVacancy]:
        response = await self.get(LIST_URL)
        items = parse_list(response.text)
        fresh = [v for v in items if v.published_at is None or v.published_at >= since]
        fresh.sort(key=lambda v: v.published_at or datetime.min, reverse=True)
        for vacancy in fresh[:DETAIL_LIMIT]:
            try:
                apply_details(vacancy, (await self.get(vacancy.url)).text)
            except (FetchError, ValueError) as exc:
                log.info("hr.ge: страница %s не разобрана: %s", vacancy.url, exc)
        return fresh
