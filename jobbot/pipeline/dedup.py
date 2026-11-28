"""Дедупликация (раздел 7): точное совпадение ссылки + кросс-источниковый отпечаток."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from jobbot.db.models import Vacancy, VacancyLink, utcnow
from jobbot.pipeline.text import fold

if TYPE_CHECKING:
    from jobbot.pipeline.normalize import NormalizedVacancy

_COMPANY_FORMS = (
    "ооо", "оао", "зао", "пао", "ао", "ип",
    "llc", "inc", "ltd", "llp", "gmbh", "corp", "co",
)
_COMPANY_FORMS_RE = re.compile(r"\b(?:" + "|".join(_COMPANY_FORMS) + r")\b")
_GRADE_IN_BRACKETS_RE = re.compile(
    r"[(\[](?:[^)\]]*\b(?:intern|junior|middle|senior|lead|principal|staff|head|"
    r"стажер|джуниор|младший|мидл|средний|сеньор|старший|ведущий|лид|руководитель)\b[^)\]]*)[)\]]"
)
_PUNCT_RE = re.compile(r"[^\w\s]|_")
_SPACES_RE = re.compile(r"\s+")
_TRACKING_PARAMS = re.compile(r"^(utm_\w+|ref|source|fbclid|gclid)$", re.IGNORECASE)


def _clean(text: str) -> str:
    text = _PUNCT_RE.sub(" ", text)
    return _SPACES_RE.sub(" ", text).strip()


def normalize_company(company: str | None) -> str:
    text = _clean(fold(company))
    return _SPACES_RE.sub(" ", _COMPANY_FORMS_RE.sub(" ", text)).strip()


def normalize_title(title: str | None) -> str:
    return _clean(_GRADE_IN_BRACKETS_RE.sub(" ", fold(title)))


def fingerprint(company: str | None, title: str | None) -> str:
    key = f"{normalize_company(company)}|{normalize_title(title)}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def normalize_url(url: str) -> str:
    """Схема и хост в нижнем регистре, без #фрагмента, utm-меток и завершающего /."""
    parts = urlsplit(url.strip())
    query = urlencode(
        [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if not _TRACKING_PARAMS.match(k)]
    )
    path = parts.path.rstrip("/") or ""
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


async def _link_exists(session: AsyncSession, item: NormalizedVacancy) -> bool:
    conditions = [VacancyLink.url == item.url]
    if item.external_id:
        conditions.append(
            (VacancyLink.source == item.source) & (VacancyLink.external_id == item.external_id)
        )
    link = await session.scalar(select(VacancyLink).where(or_(*conditions)).limit(1))
    if link is None:
        return False
    if link.source != item.source and link.external_id is None and link.url == item.url:
        # ссылку раньше сохранили как дополнительную из поста канала — теперь она «своя»
        link.source, link.external_id = item.source, item.external_id
        await session.flush()
    return True


async def _vacancy_by_extra_url(session: AsyncSession, item: NormalizedVacancy) -> int | None:
    """Пост канала ссылается на вакансию, которая уже есть (TC-06): это та же вакансия."""
    if not item.extra_urls:
        return None
    return await session.scalar(
        select(VacancyLink.vacancy_id).where(VacancyLink.url.in_(item.extra_urls)).limit(1)
    )


async def save_new(
    session: AsyncSession,
    items: list[NormalizedVacancy],
    window_days: int = 30,
    now: datetime | None = None,
) -> list[Vacancy]:
    """Сохраняет вакансии; возвращает только действительно новые (без дублей)."""
    now = now or utcnow()
    window_start = now - timedelta(days=window_days)
    new: list[Vacancy] = []
    for item in items:
        if await _link_exists(session, item):
            continue  # шаг 1: эта ссылка уже есть
        linked = await _vacancy_by_extra_url(session, item)
        if linked is not None:
            session.add(_link(linked, item, item.url, item.external_id))
            await session.flush()
            continue

        existing = await session.scalar(
            select(Vacancy)
            .where(Vacancy.fingerprint == item.fingerprint, Vacancy.first_seen_at >= window_start)
            .order_by(Vacancy.first_seen_at.desc())
            .limit(1)
        )
        if existing is not None:  # шаг 2: та же вакансия из другого источника — только ссылка
            session.add(_link(existing.id, item, item.url, item.external_id))
            await session.flush()
            continue

        vacancy = Vacancy(
            fingerprint=item.fingerprint,
            title=item.title,
            company=item.company,
            salary_from=item.salary_from,
            salary_to=item.salary_to,
            currency=item.currency,
            salary_period=item.salary_period,
            work_format=item.work_format,
            employment=item.employment,
            grade=item.grade,
            location=item.location,
            language=item.language,
            description=item.description,
            published_at=item.published_at,
            first_seen_at=now,
        )
        session.add(vacancy)
        await session.flush()
        session.add(_link(vacancy.id, item, item.url, item.external_id))
        for extra in item.extra_urls:
            session.add(_link(vacancy.id, item, extra, None))
        await session.flush()
        new.append(vacancy)
    return new


def _link(vacancy_id: int, item: NormalizedVacancy, url: str, external_id: str | None):
    return VacancyLink(
        vacancy_id=vacancy_id, source=item.source, url=url, external_id=external_id
    )
