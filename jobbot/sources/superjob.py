"""SuperJob: официальный API https://api.superjob.ru/2.0/vacancies/.

Нужен ключ приложения (Secret key) — заголовок X-Api-App-Id, регистрация на
https://api.superjob.ru/register/. Ключ — в .env (SUPERJOB_API_KEY); без него источник
не опрашивается. Для поиска вакансий авторизация пользователя не нужна («нужна для
вывода контактов»). Лимит API — 120 запросов в минуту с IP; за опрос — до MAX_PAGES
запросов. Ключевые слова профилей передаются API (поиск по ИЛИ), окончательная
фильтрация — на стороне бота.

Поля ответа описаны по документации API; на живом ключе адаптер ещё не проверялся.
"""

from __future__ import annotations

from datetime import UTC, datetime

from jobbot.sources.base import BaseSource, RawVacancy, SourceQuery
from jobbot.sources.http import HttpFetcher
from jobbot.sources.robots import RobotsChecker

API_URL = "https://api.superjob.ru/2.0/vacancies/"
PAGE_SIZE = 100
MAX_PAGES = 5
_CURRENCY = {"rub": "RUB", "usd": "USD", "eur": "EUR", "uah": None, "uzs": None}


def _title(obj) -> str:
    return (obj or {}).get("title") or "" if isinstance(obj, dict) else ""


def _employment(title: str) -> str | None:
    t = title.lower()
    if "вахт" in t:
        return "shift"
    if "неполный" in t or "частичн" in t or "подработ" in t:
        return "part"
    if "временн" in t:
        return "project"
    if "полный" in t:
        return "full"
    return None


def _work_format(item: dict) -> str | None:
    place = _title(item.get("place_of_work")).lower()
    if "на дому" in place or "удал" in place:
        return "remote"
    if "территории работодателя" in place:
        return "office"
    return None


def _grade(experience: str) -> str | None:
    t = experience.lower()
    if "без опыта" in t:
        return "junior"
    if "от 1" in t:
        return "middle"
    if "от 3" in t:
        return "senior"
    if "от 6" in t:
        return "lead"
    return None


def parse_objects(data: dict) -> list[RawVacancy]:
    result = []
    for item in data.get("objects") or []:
        if not item.get("link") or not item.get("profession"):
            continue
        salary_from = item.get("payment_from") or None
        salary_to = item.get("payment_to") or None
        has_salary = salary_from is not None or salary_to is not None
        published = None
        if item.get("date_published"):
            published = datetime.fromtimestamp(int(item["date_published"]), UTC).replace(tzinfo=None)
        description = item.get("vacancyRichText") or item.get("candidat")
        result.append(RawVacancy(
            source=SuperJobSource.name,
            url=item["link"],
            title=item["profession"],
            external_id=str(item.get("id")),
            company=(item.get("firm_name") or "").strip() or None,
            description=description,
            published_at=published,
            salary_from=float(salary_from) if salary_from else None,
            salary_to=float(salary_to) if salary_to else None,
            currency=_CURRENCY.get((item.get("currency") or "rub").lower()) if has_salary else None,
            salary_period="month" if has_salary else None,
            work_format=_work_format(item),
            employment=_employment(_title(item.get("type_of_work"))),
            grade=_grade(_title(item.get("experience"))),
            location=_title(item.get("town")) or None,
        ))
    return result


class SuperJobSource(BaseSource):
    name = "superjob"
    title = "SuperJob"

    def __init__(self, http: HttpFetcher, robots: RobotsChecker | None = None,
                 api_key: str | None = None) -> None:
        super().__init__(http, robots)
        self.api_key = api_key

    async def fetch(self, since: datetime, query: SourceQuery) -> list[RawVacancy]:
        if not self.api_key:
            raise RuntimeError("не задан SUPERJOB_API_KEY в .env")
        params: dict = {
            "date_published_from": int(since.replace(tzinfo=UTC).timestamp()),
            "count": PAGE_SIZE,
            "order_field": "date",
            "order_direction": "desc",
        }
        if query.keywords:
            params["keywords[0][srws]"] = 1  # искать в названии и описании
            params["keywords[0][skwc]"] = "or"
            params["keywords[0][keys]"] = " ".join(query.keywords)
        items: list[RawVacancy] = []
        for page in range(MAX_PAGES):
            response = await self.get(API_URL, params={**params, "page": page},
                                      headers={"X-Api-App-Id": self.api_key})
            data = response.json()
            items += parse_objects(data)
            if not data.get("more"):
                break
        return [v for v in items if v.published_at is None or v.published_at >= since]
