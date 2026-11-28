"""Мониторинг источников и очистка старых данных (раздел 8).

Мониторинг: 3 неудачных опроса подряд или 0 вакансий за 24 ч у источника, где обычно
бывают новые, → сообщение владельцу, не чаще 1 раза в сутки на источник.

Хранение: вакансии старше vacancy_retention_days удаляются (кроме избранного); скрытые
(«Скрыть») держатся fingerprint_retention_days, чтобы их дубли не приходили; история
отправленного — столько, сколько задано у пользователя в /settings.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from jobbot.config import AppConfig
from jobbot.db.models import Delivery, Profile, SourceState, User, Vacancy, VacancyLink, utcnow

log = logging.getLogger(__name__)

FAILURES_TO_ALERT = 3
ALERT_EVERY = timedelta(hours=24)
ZERO_WINDOW = timedelta(hours=24)
USUAL_WINDOW = timedelta(days=7)  # «обычно бывают новые» — были за неделю до этих суток


async def _count_new(session, source: str, since: datetime, until: datetime) -> int:
    return await session.scalar(
        select(func.count(func.distinct(VacancyLink.vacancy_id)))
        .join(Vacancy, Vacancy.id == VacancyLink.vacancy_id)
        .where(VacancyLink.source == source, Vacancy.first_seen_at >= since,
               Vacancy.first_seen_at < until)) or 0


async def source_alerts(
    sessionmaker: async_sessionmaker,
    sources: dict[str, str],
    now: datetime | None = None,
    zero_check: bool = True,
) -> list[str]:
    """sources: {имя: название}. zero_check — бот работает уже сутки (иначе «0 за 24 ч» —
    это простой самого бота, а не источника)."""
    now = now or utcnow()
    alerts = []
    async with sessionmaker() as session:
        for name, title in sources.items():
            state = await session.get(SourceState, name)
            if state is None:
                continue
            if state.last_alert_at and now - state.last_alert_at < ALERT_EVERY:
                continue
            text = None
            if (state.consecutive_failures or 0) >= FAILURES_TO_ALERT:
                text = (f"⚠️ Источник <b>{escape(title)}</b> не отвечает: "
                        f"{state.consecutive_failures} неудачных опросов подряд.\n"
                        f"Последняя ошибка: <code>{escape((state.last_error or '')[:300])}</code>")
            elif zero_check and state.last_success_at and now - state.last_success_at < ZERO_WINDOW:
                recent = await _count_new(session, name, now - ZERO_WINDOW, now + timedelta(seconds=1))
                usual = await _count_new(session, name, now - ZERO_WINDOW - USUAL_WINDOW,
                                         now - ZERO_WINDOW)
                if recent == 0 and usual > 0:
                    text = (f"⚠️ Источник <b>{escape(title)}</b> вернул 0 вакансий за 24 ч, "
                            f"хотя за прошлую неделю их было {usual}. Возможно, сменилась вёрстка "
                            f"или правила — проверьте <code>python -m jobbot.check_source {name}</code>.")
            if text:
                state.last_alert_at = now
                alerts.append(text)
                log.warning("Мониторинг: %s", text.replace("\n", " "))
        await session.commit()
    return alerts


@dataclass
class CleanupResult:
    vacancies: int = 0
    deliveries: int = 0


async def cleanup(sessionmaker: async_sessionmaker, app_config: AppConfig,
                  now: datetime | None = None) -> CleanupResult:
    now = now or utcnow()
    d = app_config.defaults
    vacancy_cut = now - timedelta(days=d.vacancy_retention_days)
    fingerprint_cut = now - timedelta(days=d.fingerprint_retention_days)
    result = CleanupResult()
    async with sessionmaker() as session:
        favorite = select(Delivery.vacancy_id).where(Delivery.status == "favorite")
        hidden = select(Delivery.vacancy_id).where(Delivery.status == "hidden")
        old_ids = list((await session.execute(
            select(Vacancy.id).where(
                Vacancy.first_seen_at < vacancy_cut,
                Vacancy.id.not_in(favorite),
                or_(Vacancy.id.not_in(hidden), Vacancy.first_seen_at < fingerprint_cut),
            ))).scalars())
        for start in range(0, len(old_ids), 500):  # SQLite: ограничение числа параметров
            chunk = old_ids[start:start + 500]
            result.deliveries += (await session.execute(
                delete(Delivery).where(Delivery.vacancy_id.in_(chunk)))).rowcount or 0
            await session.execute(delete(VacancyLink).where(VacancyLink.vacancy_id.in_(chunk)))
            result.vacancies += (await session.execute(
                delete(Vacancy).where(Vacancy.id.in_(chunk)))).rowcount or 0

        for user in (await session.execute(select(User))).scalars():
            cut = now - timedelta(days=user.history_retention_days or d.history_retention_days)
            profile_ids = select(Profile.id).where(Profile.user_id == user.id)
            # только «отправлено»: избранное, скрытое и очередь не трогаем; повтор отправки
            # исключает водяной знак профиля
            result.deliveries += (await session.execute(
                delete(Delivery).where(Delivery.profile_id.in_(profile_ids),
                                       Delivery.status == "sent", Delivery.sent_at < cut)
            )).rowcount or 0
        await session.commit()
    if result.vacancies or result.deliveries:
        log.info("Очистка: удалено вакансий %d, записей истории %d",
                 result.vacancies, result.deliveries)
    return result
