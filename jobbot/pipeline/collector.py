"""Опрос одного источника: fetch → нормализация → дедупликация → SQLite + source_state."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker

from jobbot.config import AppConfig
from jobbot.db.models import SourceState, Vacancy, utcnow
from jobbot.pipeline.dedup import save_new
from jobbot.pipeline.normalize import normalize
from jobbot.sources.base import BaseSource, RawVacancy, SourceQuery

log = logging.getLogger(__name__)


def fetch_since(
    state: SourceState | None, now: datetime, catchup_max_hours: int, lag_hours: int = 0
) -> datetime:
    """С момента последнего успешного опроса (минус запас lag_hours), не глубже catchup_max_hours."""
    floor = now - timedelta(hours=catchup_max_hours)
    if state is None or state.last_success_at is None:
        return floor
    return max(state.last_success_at - timedelta(hours=lag_hours), floor)


async def collect_source(
    source: BaseSource,
    sessionmaker: async_sessionmaker,
    app_config: AppConfig,
    query: SourceQuery | None = None,
) -> list[Vacancy] | None:
    """Возвращает новые вакансии или None при сбое (ошибка записана в source_state)."""
    started = utcnow()
    async with sessionmaker() as session:
        state = await session.get(SourceState, source.name)
        src_cfg = app_config.sources.get(source.name)
        since = fetch_since(
            state, started, app_config.defaults.catchup_max_hours,
            src_cfg.lag_hours if src_cfg else 0,
        )

    try:
        raw_items = await source.fetch(since, query or SourceQuery())
    except Exception as exc:  # сбой адаптера не должен задевать остальные звенья
        log.warning("Источник %s: ошибка опроса: %s", source.name, exc)
        await mark_failure(sessionmaker, source.name, f"{type(exc).__name__}: {exc}")
        return None

    new = await store_items(sessionmaker, app_config, source.name, raw_items, started)
    log.info("Источник %s: получено %d, новых %d", source.name, len(raw_items), len(new))
    return new


async def store_items(
    sessionmaker: async_sessionmaker,
    app_config: AppConfig,
    source_name: str,
    raw_items: list[RawVacancy],
    started: datetime | None = None,
) -> list[Vacancy]:
    """Нормализация → дедупликация → SQLite; отметка успешного опроса в source_state."""
    items = [n for n in (normalize(r) for r in raw_items) if n is not None]
    async with sessionmaker() as session:
        new = await save_new(session, items, window_days=app_config.defaults.dedup_window_days)
        await mark_success(session, source_name, started or utcnow())
        await session.commit()
    return new


async def mark_success(session, source_name: str, when: datetime) -> None:
    state = await session.get(SourceState, source_name) or SourceState(source=source_name)
    state.last_success_at = when
    state.last_error = None
    state.consecutive_failures = 0
    session.add(state)


async def mark_failure(sessionmaker: async_sessionmaker, source_name: str, error: str) -> None:
    async with sessionmaker() as session:
        state = await session.get(SourceState, source_name) or SourceState(source=source_name)
        state.last_error = error[:1000]
        state.consecutive_failures = (state.consecutive_failures or 0) + 1
        session.add(state)
        await session.commit()
