"""Планировщик: два независимых цикла — сбор с источников и доставка по профилям (раздел 5).

Интервал опроса источника = минимум из частот активных профилей, но не чаще
min_interval_min источника. Профиль «в заданное время» считается как 1 ч.
Нет активных профилей — источники не опрашиваются.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from jobbot.config import AppConfig
from jobbot.db.models import Profile, SourceState, User, utcnow
from jobbot.delivery.batch import deliver_profile
from jobbot.delivery.sender import Sender
from jobbot.maintenance import ZERO_WINDOW, cleanup, source_alerts
from jobbot.pipeline.collector import collect_source
from jobbot.pipeline.fx import refresh_rates
from jobbot.sources.base import BaseSource, SourceQuery
from jobbot.sources.http import HttpFetcher

log = logging.getLogger(__name__)

COLLECT_PREFIX = "collect:"
DELIVER_PREFIX = "deliver:"
INITIAL_JOB = "initial"
FX_JOB = "fx"
DELIVERY_OFFSET = timedelta(minutes=2)  # доставка чуть позже сбора того же интервала
TIMED_PROFILE_INTERVAL = 60
MONITOR_JOB = "monitor"
CLEANUP_JOB = "cleanup"
DOWNTIME = timedelta(minutes=30)  # дольше — догнанное помечается «за время простоя»
CATCHUP_NOTE = "за время простоя"
KEEP_ON_RESCHEDULE = (DELIVER_PREFIX + "fuse:", DELIVER_PREFIX + "now:")


def create_scheduler() -> AsyncIOScheduler:
    return AsyncIOScheduler(timezone="UTC")


def next_run_utc(scheduler: AsyncIOScheduler) -> datetime | None:
    """Ближайший опрос источников — в UTC без tzinfo, как в БД."""
    times = [
        job.next_run_time
        for job in scheduler.get_jobs()
        if job.next_run_time and (job.id.startswith(COLLECT_PREFIX) or job.id == INITIAL_JOB)
    ]
    if not times:
        return None
    return min(times).astimezone(UTC).replace(tzinfo=None)


def source_interval(profile_intervals: list[int], source_min_interval: int) -> int | None:
    if not profile_intervals:
        return None
    return max(min(profile_intervals), source_min_interval)


def profile_poll_interval(profile: Profile) -> int:
    return TIMED_PROFILE_INTERVAL if profile.schedule_times else profile.interval_min


@dataclass
class Runtime:
    scheduler: AsyncIOScheduler
    sessionmaker: async_sessionmaker
    app_config: AppConfig
    sources: dict[str, BaseSource]
    sender: Sender
    fx_http: HttpFetcher | None = None
    owner_ids: list[int] = field(default_factory=list)  # кому слать предупреждения мониторинга
    source_factory: Callable[[str], BaseSource] | None = None  # /sources: включить источник
    started_at: datetime = field(default_factory=utcnow)
    telegram_title: str | None = None  # Telegram-каналы читаются — следить и за ними
    _locks: dict[int, asyncio.Lock] = field(default_factory=dict)
    _catching_up: bool = False

    async def collect(self, name: str) -> None:
        source = self.sources.get(name)
        if source is None:  # выключили в /sources, задача ещё не снята
            return
        new = await collect_source(source, self.sessionmaker, self.app_config, await self._query())
        if new is None:
            await self.monitor({name: self._title(name)})
        elif new and not self._catching_up:
            await self.deliver_single_profiles()

    def _title(self, name: str) -> str:
        cfg = self.app_config.sources.get(name)
        return cfg.title if cfg and cfg.title else name

    async def monitor(self, names: dict[str, str] | None = None) -> None:
        """Предупредить владельца о сбоях источников (раздел 8)."""
        if names is None:
            names = {n: self._title(n) for n in self.sources}
            if self.telegram_title:
                names["telegram"] = self.telegram_title
        zero_check = utcnow() - self.started_at >= ZERO_WINDOW
        for text in await source_alerts(self.sessionmaker, names, zero_check=zero_check):
            for chat_id in self.owner_ids:
                try:
                    await self.sender.send(chat_id, text)
                except Exception:
                    log.exception("Не удалось отправить предупреждение владельцу %s", chat_id)

    async def cleanup(self) -> None:
        await cleanup(self.sessionmaker, self.app_config)

    async def deliver_single_profiles(self) -> None:
        """Поштучный режим: отправить сразу после обнаружения, не дожидаясь интервала."""
        for profile, _ in await self._active_profiles():
            if profile.delivery_mode == "single":
                await self.deliver(profile.id)

    async def _query(self) -> SourceQuery:
        """Ключевые слова для источников с серверным поиском (раздел 3, п.3).

        Если хоть один активный профиль без ключевых слов — серверный фильтр не нужен.
        """
        words: list[str] = []
        for profile, _ in await self._active_profiles():
            keywords = (profile.filters or {}).get("keywords") or []
            if not keywords:
                return SourceQuery()
            words += [k.lstrip("+").strip() for k in keywords if k.lstrip("+").strip()]
        return SourceQuery(keywords=list(dict.fromkeys(words)))

    async def deliver(self, profile_id: int, force_batch: bool = False, **options):
        """options — note, ignore_quiet, cap (см. deliver_profile)."""
        lock = self._locks.setdefault(profile_id, asyncio.Lock())
        async with lock:  # сбор с разных источников не должен слать один профиль параллельно
            try:
                result = await deliver_profile(profile_id, self.sessionmaker, self.sender,
                                               self.app_config, force_batch=force_batch,
                                               **options)
            except Exception:
                log.exception("Доставка профиля %s не удалась", profile_id)
                return None
        if result.fused_until is not None:  # предохранитель: остаток — пачкой в конце часа
            self.scheduler.add_job(
                self.deliver, args=[profile_id], kwargs={"force_batch": True},
                id=f"{DELIVER_PREFIX}fuse:{profile_id}", replace_existing=True,
                next_run_time=result.fused_until.replace(tzinfo=UTC),
                misfire_grace_time=3600, coalesce=True)
        return result

    async def refresh_fx(self) -> None:
        if self.fx_http is not None:
            await refresh_rates(self.fx_http, self.sessionmaker)

    async def last_activity(self) -> datetime | None:
        async with self.sessionmaker() as session:
            return await session.scalar(select(func.max(SourceState.last_success_at)))

    async def initial_cycle(self) -> None:
        """При старте: обновить курсы, догнать пропущенное по всем источникам и доставить.

        Если бот был выключен дольше DOWNTIME, догнанное приходит одной пачкой
        с пометкой «за время простоя» (раздел 8)."""
        last = await self.last_activity()
        downtime = last is not None and self.started_at - last >= DOWNTIME
        await self.refresh_fx()
        self._catching_up = True
        try:
            await asyncio.gather(*(self.collect(name) for name in self.sources))
        finally:
            self._catching_up = False
        for profile, _ in await self._active_profiles():
            if downtime and profile.last_vacancy_id is not None:
                await self.deliver(profile.id, force_batch=True, note=CATCHUP_NOTE)
            else:
                await self.deliver(profile.id)

    async def collect_due(self) -> None:
        """/now: опросить источники, у которых прошёл их минимальный интервал (лимиты площадок
        важнее срочности), остальное — из базы."""
        async with self.sessionmaker() as session:
            states = {s.source: s for s in (await session.execute(select(SourceState))).scalars()}
        now = utcnow()
        due = []
        for name in self.sources:
            state = states.get(name)
            min_gap = timedelta(minutes=self.app_config.sources[name].min_interval_min)
            if state is None or state.last_success_at is None or now - state.last_success_at >= min_gap:
                due.append(name)
        if due:
            await self.refresh_fx()
            self._catching_up = True  # поштучные профили получат своё обычным порядком
            try:
                await asyncio.gather(*(self.collect(name) for name in due))
            finally:
                self._catching_up = False

    async def set_source_enabled(self, name: str, enabled: bool) -> str | None:
        """/sources: включить/выключить опрашиваемый источник сразу. None — успешно,
        иначе причина, почему источник не опрашивается."""
        self.app_config.sources[name].enabled = enabled
        if not enabled:
            self.sources.pop(name, None)
        elif name not in self.sources:
            if self.source_factory is None:
                return "нет адаптера"
            try:
                self.sources[name] = self.source_factory(name)
            except LookupError as exc:
                return str(exc)
        await self.reschedule()
        return None

    async def ensure_collected(self) -> None:
        """Для пробного поиска: опросить источники, которые ещё ни разу не отвечали."""
        async with self.sessionmaker() as session:
            ok = {s.source for s in (await session.execute(select(SourceState))).scalars()
                  if s.last_success_at is not None}
        missing = [name for name in self.sources if name not in ok]
        if missing:
            await self.refresh_fx()
            await asyncio.gather(*(self.collect(name) for name in missing))

    async def _active_profiles(self) -> list[tuple[Profile, User]]:
        async with self.sessionmaker() as session:
            rows = await session.execute(
                select(Profile, User).join(User, User.id == Profile.user_id)
                .where(Profile.enabled.is_(True))
            )
            return [(p, u) for p, u in rows.all()]

    def _remove_jobs(self) -> None:
        for job in self.scheduler.get_jobs():
            if job.id.startswith(KEEP_ON_RESCHEDULE):  # разовые: «сразу» и конец часа
                continue
            if job.id.startswith((COLLECT_PREFIX, DELIVER_PREFIX)):
                job.remove()

    async def setup_jobs(self, now: datetime | None = None, initial: bool = True) -> None:
        now = now or datetime.now(UTC)
        self._remove_jobs()
        active = await self._active_profiles()
        intervals = [profile_poll_interval(p) for p, _ in active]

        for name in self.sources:
            minutes = source_interval(intervals, self.app_config.sources[name].min_interval_min)
            if minutes is None:
                log.info("Нет активных профилей — источник %s не опрашивается", name)
                continue
            self.scheduler.add_job(
                self.collect, IntervalTrigger(minutes=minutes), args=[name],
                id=COLLECT_PREFIX + name, replace_existing=True,
                next_run_time=now + timedelta(minutes=minutes),
                max_instances=1, coalesce=True, misfire_grace_time=300,
            )
            log.info("Источник %s: опрос каждые %d мин", name, minutes)

        for p, user in active:
            if p.quiet_mode == "defer" and p.quiet_from and p.quiet_to and p.quiet_from != p.quiet_to:
                self.scheduler.add_job(  # «Отложить»: накопленное — одной пачкой в конце тишины
                    self.deliver, CronTrigger(hour=p.quiet_to.hour, minute=p.quiet_to.minute,
                                              timezone=user.timezone),
                    args=[p.id], kwargs={"force_batch": True},
                    id=f"{DELIVER_PREFIX}quiet:{p.id}", replace_existing=True,
                    max_instances=1, coalesce=True, misfire_grace_time=3600,
                )
            if p.schedule_times:
                for hhmm in p.schedule_times:
                    t = time.fromisoformat(hhmm)
                    self.scheduler.add_job(
                        self.deliver, CronTrigger(hour=t.hour, minute=t.minute,
                                                  timezone=user.timezone),
                        args=[p.id], id=f"{DELIVER_PREFIX}{p.id}:{hhmm}", replace_existing=True,
                        max_instances=1, coalesce=True, misfire_grace_time=1800,
                    )
            else:
                self.scheduler.add_job(
                    self.deliver, IntervalTrigger(minutes=p.interval_min), args=[p.id],
                    id=DELIVER_PREFIX + str(p.id), replace_existing=True,
                    next_run_time=now + timedelta(minutes=p.interval_min) + DELIVERY_OFFSET,
                    max_instances=1, coalesce=True, misfire_grace_time=300,
                )

        if self.fx_http is not None:
            self.scheduler.add_job(self.refresh_fx, IntervalTrigger(hours=24), id=FX_JOB,
                                   replace_existing=True, max_instances=1, coalesce=True)
        self.scheduler.add_job(self.monitor, IntervalTrigger(hours=1), id=MONITOR_JOB,
                               replace_existing=True, max_instances=1, coalesce=True,
                               next_run_time=now + timedelta(minutes=30))
        self.scheduler.add_job(self.cleanup, IntervalTrigger(hours=24), id=CLEANUP_JOB,
                               replace_existing=True, max_instances=1, coalesce=True,
                               next_run_time=now + timedelta(minutes=10))

        if initial and active and self.sources:
            self.scheduler.add_job(self.initial_cycle, id=INITIAL_JOB, next_run_time=now,
                                   replace_existing=True)

    async def reschedule(self) -> None:
        """После изменения профилей в чате."""
        await self.setup_jobs(initial=False)

    async def deliver_soon(self, profile_id: int) -> None:
        """Первая доставка нового профиля — сразу, не дожидаясь интервала."""
        self.scheduler.add_job(self.deliver, args=[profile_id],
                               id=f"{DELIVER_PREFIX}now:{profile_id}", replace_existing=True,
                               next_run_time=datetime.now(UTC))
