"""Импорт профилей из config.yaml в БД при старте.

Профиль ищется по (владелец, название): нет — создаётся, есть — обновляется из файла,
но только если его не меняли в чате (раздел 6: изменения в чате имеют приоритет).
Профили, которых нет в конфиге, не трогаются.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jobbot.config import AppConfig
from jobbot.db.models import Profile, User

log = logging.getLogger(__name__)


async def get_or_create_user(session: AsyncSession, telegram_id: int, default_tz: str) -> User:
    user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
    if user is None:
        user = User(telegram_id=telegram_id, timezone=default_tz)
        session.add(user)
        await session.flush()
    return user


async def import_profiles(
    session: AsyncSession, app_config: AppConfig, allowed_user_ids: list[int]
) -> list[Profile]:
    result = []
    for cfg in app_config.profiles:
        owner = cfg.user_id or (allowed_user_ids[0] if allowed_user_ids else None)
        if owner is None or owner not in allowed_user_ids:
            log.warning("Профиль «%s»: владелец %s не в ALLOWED_USER_IDS — пропущен", cfg.name, owner)
            continue
        user = await get_or_create_user(session, owner, app_config.defaults.timezone)
        profile = await session.scalar(
            select(Profile).where(Profile.user_id == user.id, Profile.name == cfg.name)
        )
        if profile is None:
            profile = Profile(user_id=user.id, name=cfg.name, managed_by_config=True)
            session.add(profile)
        elif not profile.managed_by_config:
            log.info("Профиль «%s» изменён в чате — config.yaml его не перезаписывает", cfg.name)
            continue
        profile.enabled = cfg.enabled
        profile.filters = cfg.filters()
        profile.interval_min = cfg.interval_min
        profile.schedule_times = [t.strftime("%H:%M") for t in cfg.schedule_times] or None
        profile.delivery_mode = cfg.delivery_mode
        profile.quiet_from = cfg.quiet_from
        profile.quiet_to = cfg.quiet_to
        profile.quiet_mode = cfg.quiet_mode if cfg.quiet_from else None
        profile.strict_unknown = cfg.strict_unknown
        result.append(profile)
    await session.commit()
    return result
