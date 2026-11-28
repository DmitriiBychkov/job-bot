"""Тихий режим профиля (раздел 5): интервал в часовом поясе пользователя, может идти через полночь."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


def in_window(start: time | None, end: time | None, t: time) -> bool:
    if start is None or end is None or start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end  # 23:00–08:00


def quiet_state(profile, now_utc: datetime, tz: str) -> str | None:
    """None — не тихо; «defer» — копить до конца интервала; «silent» — слать без звука."""
    local = now_utc.replace(tzinfo=UTC).astimezone(ZoneInfo(tz))
    if not in_window(profile.quiet_from, profile.quiet_to, local.time().replace(tzinfo=None)):
        return None
    return profile.quiet_mode or "defer"


def hour_bounds(now_utc: datetime, tz: str) -> tuple[datetime, datetime]:
    """Начало и конец текущего часа по часам пользователя — в UTC без tzinfo."""
    local = now_utc.replace(tzinfo=UTC).astimezone(ZoneInfo(tz))
    start = local.replace(minute=0, second=0, microsecond=0)
    to_utc = lambda d: d.astimezone(UTC).replace(tzinfo=None)  # noqa: E731
    return to_utc(start), to_utc(start + timedelta(hours=1))
