"""Remotive: публичный JSON https://remotive.com/api/remote-jobs.

Условия из ответа API: ссылаться на страницу вакансии на Remotive и указывать Remotive
как источник; запрашивать не чаще 4 раз в сутки (иначе блокировка); вакансии в
бесплатном API показываются с задержкой 24 ч. Поэтому в config.yaml для remotive:
min_interval_min: 360 и lag_hours: 48.

Серверный поиск (search=) — по одной строке; профили задают несколько слов через ИЛИ,
поэтому забираем всё и фильтруем на стороне бота.
"""

from __future__ import annotations

from datetime import UTC, datetime

from jobbot.pipeline.salary_text import infer_period, parse_salary_text
from jobbot.sources.base import BaseSource, RawVacancy, SourceQuery

API_URL = "https://remotive.com/api/remote-jobs"
_EMPLOYMENT = {
    "full_time": "full", "part_time": "part", "contract": "project", "freelance": "project",
    "internship": "internship",
}


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt.astimezone(UTC).replace(tzinfo=None) if dt.tzinfo else dt  # отдают UTC без зоны


def parse_jobs(data: dict) -> list[RawVacancy]:
    result = []
    for job in data.get("jobs") or []:
        if not job.get("url") or not job.get("title"):
            continue
        salary = parse_salary_text(job.get("salary"))
        result.append(RawVacancy(
            source=RemotiveSource.name,
            url=job["url"],
            title=job["title"],
            external_id=str(job.get("id")) if job.get("id") else None,
            company=(job.get("company_name") or "").strip() or None,
            description=job.get("description"),
            published_at=_parse_date(job.get("publication_date")),
            salary_from=salary.salary_from if salary else None,
            salary_to=salary.salary_to if salary else None,
            currency=salary.currency if salary else None,
            salary_period=infer_period(salary) if salary else None,
            work_format="remote",
            employment=_EMPLOYMENT.get(job.get("job_type") or ""),
            location=(job.get("candidate_required_location") or "").strip() or None,
        ))
    return result


class RemotiveSource(BaseSource):
    name = "remotive"
    title = "Remotive"

    async def fetch(self, since: datetime, query: SourceQuery) -> list[RawVacancy]:
        response = await self.get(API_URL)
        items = parse_jobs(response.json())
        return [v for v in items if v.published_at is None or v.published_at >= since]
