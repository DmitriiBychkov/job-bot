"""Текст для /status: аптайм, следующий опрос, вакансии за 24 ч по источникам."""

from __future__ import annotations

from datetime import datetime, timedelta
from html import escape
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jobbot.config import AppConfig
from jobbot.db.models import SourceState, Vacancy, VacancyLink, utcnow


def format_uptime(delta: timedelta) -> str:
    total_min = int(delta.total_seconds() // 60)
    days, rem = divmod(total_min, 24 * 60)
    hours, minutes = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} д")
    if days or hours:
        parts.append(f"{hours} ч")
    parts.append(f"{minutes} мин")
    return " ".join(parts)


def _fmt_local(dt_utc_naive: datetime, tz: ZoneInfo) -> str:
    return dt_utc_naive.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).strftime("%d.%m.%Y %H:%M")


async def vacancies_last_24h(session: AsyncSession, now: datetime) -> dict[str, int]:
    since = now - timedelta(hours=24)
    stmt = (
        select(VacancyLink.source, func.count(func.distinct(VacancyLink.vacancy_id)))
        .join(Vacancy, Vacancy.id == VacancyLink.vacancy_id)
        .where(Vacancy.first_seen_at >= since)
        .group_by(VacancyLink.source)
    )
    return {source: count for source, count in (await session.execute(stmt)).all()}


async def build_status_text(
    session: AsyncSession,
    app_config: AppConfig,
    started_at: datetime,
    next_poll_at: datetime | None,
    tz_name: str,
    now: datetime | None = None,
    skipped: dict[str, str] | None = None,
    telegram_summary: str | None = None,
) -> str:
    now = now or utcnow()
    tz = ZoneInfo(tz_name)
    counts = await vacancies_last_24h(session, now)
    states = {s.source: s for s in (await session.execute(select(SourceState))).scalars()}

    lines = [
        "<b>Статус</b>",
        f"Аптайм: {format_uptime(now - started_at)}",
        "Следующий опрос: "
        + (_fmt_local(next_poll_at, tz) if next_poll_at else "не запланирован"),
        "",
        "<b>Вакансий за 24 ч по источникам:</b>",
    ]
    enabled = app_config.enabled_sources()
    if not enabled:
        lines.append("Нет включённых источников")
    for name, src in enabled.items():
        title = escape(src.title or name)
        line = f"• {title}: {counts.get(name, 0)}"
        state = states.get(name)
        if skipped and name in skipped:
            line = f"• {title}: не опрашивается — {escape(skipped[name])}"
        elif name == "telegram" and telegram_summary:  # посты приходят событиями, не опросом
            line += f" ({escape(telegram_summary)})"
        elif state and state.last_error and state.consecutive_failures:
            line += f" (ошибка: {escape(state.last_error[:80])})"
        elif state and state.last_success_at:
            line += f" (последний опрос {_fmt_local(state.last_success_at, tz)})"
        else:
            line += " (ещё не опрашивался)"
        lines.append(line)
    return "\n".join(lines)
