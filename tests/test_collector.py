from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select

from jobbot.config import AppConfig, ProfileConfig
from jobbot.db.config_import import import_profiles
from jobbot.db.models import Profile, SourceState, User, Vacancy
from jobbot.pipeline.collector import collect_source, fetch_since
from jobbot.scheduler import (
    COLLECT_PREFIX,
    DELIVER_PREFIX,
    INITIAL_JOB,
    Runtime,
    create_scheduler,
    next_run_utc,
    source_interval,
)
from jobbot.sources.base import BaseSource, RawVacancy

NOW = datetime(2026, 11, 27, 12, 0)


class FakeSource(BaseSource):
    name = "remoteok"
    title = "Remote OK"

    def __init__(self, items=None, error: Exception | None = None):
        self.items, self.error, self.calls = items or [], error, []

    async def fetch(self, since, query):
        self.calls.append(since)
        if self.error:
            raise self.error
        return self.items


def raw(i: int) -> RawVacancy:
    return RawVacancy(source="remoteok", url=f"https://r.com/{i}", external_id=str(i),
                      title=f"QA {i}", company="Acme")


def test_fetch_since():
    assert fetch_since(None, NOW, 72) == NOW - timedelta(hours=72)
    state = SourceState(source="x", last_success_at=NOW - timedelta(hours=1))
    assert fetch_since(state, NOW, 72) == NOW - timedelta(hours=1)
    assert fetch_since(state, NOW, 72, lag_hours=48) == NOW - timedelta(hours=49)
    old = SourceState(source="x", last_success_at=NOW - timedelta(days=10))
    assert fetch_since(old, NOW, 72) == NOW - timedelta(hours=72)  # не глубже 72 ч


async def test_collect_success_saves_and_updates_state(sessionmaker, app_config):
    src = FakeSource([raw(1), raw(2), raw(1)])
    new = await collect_source(src, sessionmaker, app_config)
    assert len(new) == 2
    async with sessionmaker() as s:
        state = await s.get(SourceState, "remoteok")
        assert state.last_success_at is not None and state.consecutive_failures == 0
        assert await s.scalar(select(func.count()).select_from(Vacancy)) == 2
    assert await collect_source(src, sessionmaker, app_config) == []


async def test_collect_failure_counts(sessionmaker, app_config):
    src = FakeSource(error=RuntimeError("HTTP 500"))
    assert await collect_source(src, sessionmaker, app_config) is None
    assert await collect_source(src, sessionmaker, app_config) is None
    async with sessionmaker() as s:
        state = await s.get(SourceState, "remoteok")
    assert state.consecutive_failures == 2
    assert "HTTP 500" in state.last_error

    src.error = None
    await collect_source(src, sessionmaker, app_config)
    async with sessionmaker() as s:
        state = await s.get(SourceState, "remoteok")
    assert state.consecutive_failures == 0 and state.last_error is None


# --- импорт профилей -------------------------------------------------------

async def test_import_profiles(sessionmaker):
    cfg = AppConfig(profiles=[
        ProfileConfig(name="QA", keywords="qa, +remote", interval_min=30),
        ProfileConfig(name="Чужой", user_id=999),
    ])
    async with sessionmaker() as s:
        imported = await import_profiles(s, cfg, [111, 222])
    assert [p.name for p in imported] == ["QA"]

    cfg.profiles[0].keywords = ["tester"]
    async with sessionmaker() as s:
        await import_profiles(s, cfg, [111])
        profiles = (await s.execute(select(Profile))).scalars().all()
        user = await s.scalar(select(User))
    assert len(profiles) == 1
    assert profiles[0].filters["keywords"] == ["tester"]
    assert profiles[0].managed_by_config is True

    # после правки в чате файл профиль не перезаписывает
    async with sessionmaker() as s:
        p = await s.scalar(select(Profile))
        p.managed_by_config = False
        await s.commit()
    cfg.profiles[0].keywords = ["other"]
    async with sessionmaker() as s:
        assert await import_profiles(s, cfg, [111]) == []
        assert (await s.scalar(select(Profile))).filters["keywords"] == ["tester"]
    assert profiles[0].interval_min == 30
    assert user.telegram_id == 111


def test_profile_interval_validation():
    with pytest.raises(ValueError):
        ProfileConfig(name="x", interval_min=45)


# --- планировщик -----------------------------------------------------------

def test_source_interval():
    assert source_interval([], 15) is None
    assert source_interval([60, 30], 15) == 30
    assert source_interval([15], 30) == 30  # не чаще лимита источника


async def test_setup_jobs(sessionmaker, app_config):
    async with sessionmaker() as s:
        u = User(telegram_id=111)
        s.add(u)
        await s.flush()
        s.add_all([Profile(user_id=u.id, name="A", interval_min=60),
                   Profile(user_id=u.id, name="B", interval_min=30),
                   Profile(user_id=u.id, name="C", interval_min=15, enabled=False)])
        await s.commit()
    scheduler = create_scheduler()
    rt = Runtime(scheduler, sessionmaker, app_config, {"remoteok": FakeSource()}, sender=None)
    from datetime import UTC
    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    await rt.setup_jobs(now=now)
    jobs = {j.id: j for j in scheduler.get_jobs()}
    assert set(jobs) == {COLLECT_PREFIX + "remoteok", DELIVER_PREFIX + "1", DELIVER_PREFIX + "2",
                         INITIAL_JOB, "monitor", "cleanup"}
    assert jobs[COLLECT_PREFIX + "remoteok"].trigger.interval == timedelta(minutes=30)
    assert next_run_utc(scheduler) == NOW  # initial — сразу


async def test_setup_jobs_without_profiles(sessionmaker, app_config):
    scheduler = create_scheduler()
    rt = Runtime(scheduler, sessionmaker, app_config, {"remoteok": FakeSource()}, sender=None)
    await rt.setup_jobs()
    assert {j.id for j in scheduler.get_jobs()} == {"monitor", "cleanup"}


async def test_initial_cycle_collects_then_delivers(sessionmaker, app_config):
    async with sessionmaker() as s:
        u = User(telegram_id=111)
        s.add(u)
        await s.flush()
        s.add(Profile(user_id=u.id, name="QA", filters={"keywords": ["qa"]}))
        await s.commit()

    sent = []

    class Sender:
        async def send(self, chat_id, text, disable_notification=False, **kw):
            sent.append(text)
            from types import SimpleNamespace
            return SimpleNamespace(message_id=1)

    rt = Runtime(create_scheduler(), sessionmaker, app_config,
                 {"remoteok": FakeSource([raw(1), raw(2)])}, Sender())
    await rt.initial_cycle()
    assert len(sent) == 1 and "2 новые вакансии" in sent[0]


async def test_setup_jobs_schedule_times_and_reschedule(sessionmaker, app_config):
    async with sessionmaker() as s:
        u = User(telegram_id=111, timezone="Asia/Tbilisi")
        s.add(u)
        await s.flush()
        s.add(Profile(user_id=u.id, name="T", schedule_times=["09:00", "18:00"]))
        await s.commit()
    scheduler = create_scheduler()
    rt = Runtime(scheduler, sessionmaker, app_config, {"remoteok": FakeSource()}, sender=None)
    await rt.setup_jobs(initial=False)
    jobs = {j.id: j for j in scheduler.get_jobs()}
    assert set(jobs) == {"collect:remoteok", "deliver:1:09:00", "deliver:1:18:00",
                         "monitor", "cleanup"}
    assert jobs["collect:remoteok"].trigger.interval == timedelta(minutes=60)
    assert str(jobs["deliver:1:09:00"].trigger.timezone) == "Asia/Tbilisi"

    async with sessionmaker() as s:
        (await s.get(Profile, 1)).enabled = False
        await s.commit()
    await rt.reschedule()
    assert {j.id for j in scheduler.get_jobs()} == {"monitor", "cleanup"}


async def test_ensure_collected_only_missing(sessionmaker, app_config):
    src = FakeSource([raw(1)])
    rt = Runtime(create_scheduler(), sessionmaker, app_config, {"remoteok": src}, sender=None)
    await rt.ensure_collected()
    await rt.ensure_collected()
    assert len(src.calls) == 1


async def test_runtime_query_union_of_keywords(sessionmaker, app_config):
    async with sessionmaker() as s:
        u = User(telegram_id=111)
        s.add(u)
        await s.flush()
        s.add_all([Profile(user_id=u.id, name="A", filters={"keywords": ["qa", "+remote"]}),
                   Profile(user_id=u.id, name="B", filters={"keywords": ["qa", "тестировщик"]})])
        await s.commit()
    rt = Runtime(create_scheduler(), sessionmaker, app_config, {}, sender=None)
    assert (await rt._query()).keywords == ["qa", "remote", "тестировщик"]

    async with sessionmaker() as s:
        s.add(Profile(user_id=1, name="C", filters={}))  # профиль без слов — без серверного фильтра
        await s.commit()
    assert (await rt._query()).keywords == []
