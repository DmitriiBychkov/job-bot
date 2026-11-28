"""Нормализация RawVacancy → единый формат перед дедупликацией и сохранением."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from jobbot.pipeline.dedup import fingerprint, normalize_url
from jobbot.pipeline.extract import (
    EMPLOYMENTS,
    GRADES,
    detect_employment,
    detect_grade,
    detect_language,
    detect_work_format,
)
from jobbot.pipeline.text import html_to_text
from jobbot.sources.base import RawVacancy

_PERIODS = {"hour", "month", "year"}
_FORMATS = {"remote", "office", "hybrid"}


@dataclass(slots=True)
class NormalizedVacancy:
    source: str
    url: str
    title: str
    fingerprint: str
    external_id: str | None = None
    company: str | None = None
    description: str | None = None
    published_at: datetime | None = None
    salary_from: float | None = None
    salary_to: float | None = None
    currency: str | None = None
    salary_period: str | None = None
    work_format: str | None = None
    employment: str | None = None
    grade: str | None = None
    location: str | None = None
    language: str | None = None
    extra_urls: list[str] = field(default_factory=list)


def _to_utc_naive(dt: datetime | None) -> datetime | None:
    if dt is None or dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def _strip(text: str | None) -> str | None:
    if text is None:
        return None
    text = " ".join(text.split())
    return text or None


def normalize(raw: RawVacancy) -> NormalizedVacancy | None:
    """None — если без названия или ссылки такую вакансию показать нельзя."""
    title = _strip(html_to_text(raw.title))
    if not title or not raw.url:
        return None
    company = _strip(raw.company)
    salary_from, salary_to = raw.salary_from, raw.salary_to
    if salary_from and salary_to and salary_from > salary_to:
        salary_from, salary_to = salary_to, salary_from
    has_salary = salary_from is not None or salary_to is not None
    description = html_to_text(raw.description)
    location = _strip(raw.location)
    work_format = raw.work_format if raw.work_format in _FORMATS else None
    grade = raw.grade if raw.grade in GRADES else None
    employment = raw.employment if raw.employment in EMPLOYMENTS else None
    url = normalize_url(raw.url)
    extra = [u for u in dict.fromkeys(normalize_url(x) for x in raw.extra_urls) if u != url]

    return NormalizedVacancy(
        source=raw.source,
        url=url,
        title=title,
        fingerprint=fingerprint(company, title),
        external_id=raw.external_id,
        company=company,
        description=description,
        published_at=_to_utc_naive(raw.published_at),
        salary_from=salary_from,
        salary_to=salary_to,
        currency=raw.currency.upper() if has_salary and raw.currency else None,
        salary_period=raw.salary_period if has_salary and raw.salary_period in _PERIODS else None,
        work_format=work_format or detect_work_format(title, location, description),
        employment=employment or detect_employment(title, description),
        grade=grade or detect_grade(title, description),
        location=location,
        language=detect_language(title, description),
        extra_urls=extra,
    )
