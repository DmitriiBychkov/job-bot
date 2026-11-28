"""We Work Remotely: RSS https://weworkremotely.com/remote-jobs.rss.

Заголовок — «Компания: Должность». Регион (region) — ограничение по стране для удалёнки
(«Asia Only», «Anywhere in the World»). В ленте ttl=60, поэтому опрос не чаще раза в час.
"""

from __future__ import annotations

import calendar
from datetime import UTC, datetime

import feedparser

from jobbot.pipeline.salary_text import infer_period, parse_salary_text
from jobbot.sources.base import BaseSource, RawVacancy, SourceQuery

RSS_URL = "https://weworkremotely.com/remote-jobs.rss"
_EMPLOYMENT = {"full-time": "full", "part-time": "part", "contract": "project",
               "freelance": "project", "internship": "internship"}


def split_title(title: str) -> tuple[str | None, str]:
    company, sep, position = title.partition(":")
    if not sep or not position.strip():
        return None, title.strip()
    return company.strip() or None, position.strip()


def parse_feed(content: bytes) -> list[RawVacancy]:
    feed = feedparser.parse(content)
    result = []
    for e in feed.entries:
        link = e.get("link")
        if not link or not e.get("title"):
            continue
        company, position = split_title(e.title)
        published = None
        if e.get("published_parsed"):
            published = datetime.fromtimestamp(calendar.timegm(e.published_parsed), UTC
                                               ).replace(tzinfo=None)
        description = e.get("summary")
        salary = parse_salary_text(e.get("salary")) if e.get("salary") else None
        result.append(RawVacancy(
            source=WeWorkRemotelySource.name,
            url=link,
            title=position,
            external_id=e.get("id") or link,
            company=company,
            description=description,
            published_at=published,
            salary_from=salary.salary_from if salary else None,
            salary_to=salary.salary_to if salary else None,
            currency=salary.currency if salary else None,
            salary_period=infer_period(salary) if salary else None,
            work_format="remote",
            employment=_EMPLOYMENT.get((e.get("type") or "").strip().lower()),
            location=(e.get("region") or "").strip() or None,
        ))
    return result


class WeWorkRemotelySource(BaseSource):
    name = "weworkremotely"
    title = "We Work Remotely"

    async def fetch(self, since: datetime, query: SourceQuery) -> list[RawVacancy]:
        response = await self.get(RSS_URL)
        items = parse_feed(response.content)
        return [v for v in items if v.published_at is None or v.published_at >= since]
