"""Remote OK: публичный JSON https://remoteok.com/api.

Условия API: первый элемент массива — юридическое уведомление; обязательно ссылаться
на страницу вакансии на Remote OK и указывать Remote OK как источник.
Поиска по ключевым словам API не даёт — фильтрация целиком на стороне бота.
"""

from __future__ import annotations

from datetime import UTC, datetime

from jobbot.sources.base import BaseSource, RawVacancy, SourceQuery

API_URL = "https://remoteok.com/api"


def _parse_date(item: dict) -> datetime | None:
    if item.get("epoch"):
        return datetime.fromtimestamp(int(item["epoch"]), UTC).replace(tzinfo=None)
    if item.get("date"):
        dt = datetime.fromisoformat(item["date"])
        return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt
    return None


def _salary(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def parse_items(data: list) -> list[RawVacancy]:
    result = []
    for item in data:
        if not isinstance(item, dict) or "id" not in item or "position" not in item:
            continue  # юридическое уведомление и мусор
        url = item.get("url") or item.get("apply_url")
        if not url:
            continue
        salary_from, salary_to = _salary(item.get("salary_min")), _salary(item.get("salary_max"))
        has_salary = salary_from is not None or salary_to is not None
        result.append(
            RawVacancy(
                source=RemoteOkSource.name,
                url=url,
                title=item["position"],
                external_id=str(item["id"]),
                company=item.get("company") or None,
                description=item.get("description") or None,
                published_at=_parse_date(item),
                salary_from=salary_from,
                salary_to=salary_to,
                currency="USD" if has_salary else None,
                salary_period="year" if has_salary else None,
                work_format="remote",
                location=(item.get("location") or "").strip() or None,
            )
        )
    return result


class RemoteOkSource(BaseSource):
    name = "remoteok"
    title = "Remote OK"

    async def fetch(self, since: datetime, query: SourceQuery) -> list[RawVacancy]:
        response = await self.get(API_URL)
        items = parse_items(response.json())
        return [v for v in items if v.published_at is None or v.published_at >= since]
