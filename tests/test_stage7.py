"""Этап 7: мониторинг, догон после простоя, очистка, /settings, /history, /export, /export_config,
/now, /pause, /resume, /sources."""

import csv
import io
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from aiogram.filters import CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, User as TgUser
from sqlalchemy import func, select

from jobbot.bot import history_cmd, settings_cmd
from jobbot.config import ProfileConfig, load_app_config
from jobbot.config_edit import replace_source_enabled, save_source_enabled
from jobbot.db.models import (
    Delivery,
    Profile,
    SourceState,
    User,
    Vacancy,
    VacancyLink,
    utcnow,
)
from jobbot.delivery.batch import deliver_profile
from jobbot.maintenance import cleanup, source_alerts
from jobbot.scheduler import CATCHUP_NOTE, Runtime, create_scheduler
from jobbot.sources.base import RawVacancy
from jobbot.sources.registry import make_source

UID = 111
NOW = datetime(2026, 11, 27, 8, 10)


class FakeSender:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, chat_id, text, disable_notification=False, reply_markup=None,
                   preview_url=None):
        self.sent.append(dict(chat_id=chat_id, text=text, silent=disable_notification))
        return SimpleNamespace(message_id=len(self.sent))


async def add_vacancy(s, title="QA Engineer", source="remoteok", seen=None, n=[0], company="Acme"):
    n[0] += 1
    v = Vacancy(fingerprint=f"fp{n[0]}", title=title, company=company,
                first_seen_at=seen or utcnow(), published_at=seen or utcnow())
    s.add(v)
    await s.flush()
    s.add(VacancyLink(vacancy_id=v.id, source=source, url=f"https://x.test/{n[0]}",
                      external_id=str(n[0])))
    return v


async def make_user(s, **kw) -> User:
    user = User(telegram_id=UID, timezone="Asia/Tbilisi", **kw)
    s.add(user)
    await s.flush()
    return user


# --- мониторинг -------------------------------------------------------------------------

async def test_alert_after_three_failures_once_a_day(sessionmaker):
    async with sessionmaker() as s:
        s.add(SourceState(source="habr", consecutive_failures=3, last_error="HTTPStatusError: 500"))
        s.add(SourceState(source="hr_ge", consecutive_failures=2, last_error="x"))
        await s.commit()
    names = {"habr": "Хабр Карьера", "hr_ge": "hr.ge"}
    alerts = await source_alerts(sessionmaker, names, now=NOW)
    assert len(alerts) == 1 and "Хабр Карьера</b> не отвечает: 3" in alerts[0] and "500" in alerts[0]
    assert await source_alerts(sessionmaker, names, now=NOW + timedelta(hours=5)) == []
    assert len(await source_alerts(sessionmaker, names, now=NOW + timedelta(hours=25))) == 1


async def test_alert_zero_in_24h_when_usually_some(sessionmaker):
    async with sessionmaker() as s:
        s.add(SourceState(source="remoteok", consecutive_failures=0,
                          last_success_at=NOW - timedelta(minutes=10)))
        s.add(SourceState(source="hr_ge", consecutive_failures=0,
                          last_success_at=NOW - timedelta(minutes=10)))
        await add_vacancy(s, source="remoteok", seen=NOW - timedelta(days=3))
        await add_vacancy(s, source="hr_ge", seen=NOW - timedelta(days=3))
        await add_vacancy(s, source="hr_ge", seen=NOW - timedelta(hours=2))
        await s.commit()
    names = {"remoteok": "Remote OK", "hr_ge": "hr.ge"}
    assert await source_alerts(sessionmaker, names, now=NOW, zero_check=False) == []
    alerts = await source_alerts(sessionmaker, names, now=NOW)
    assert len(alerts) == 1 and "Remote OK</b> вернул 0 вакансий за 24 ч" in alerts[0]
    assert "check_source remoteok" in alerts[0]


class Failing:
    name, title = "habr_career", "Хабр Карьера"

    async def fetch(self, since, query):
        raise RuntimeError("HTTP 500")


class Working:
    name, title = "remoteok", "Remote OK"

    def __init__(self):
        self.calls = 0

    async def fetch(self, since, query):
        self.calls += 1
        return [RawVacancy(source="remoteok", url=f"https://r.test/{self.calls}", title=f"QA {self.calls}",
                           external_id=str(self.calls))]


async def test_tc08_three_500s_one_warning_others_work(sessionmaker, app_config):
    sender, working = FakeSender(), Working()
    rt = Runtime(create_scheduler(), sessionmaker, app_config,
                 {"habr_career": Failing(), "remoteok": working}, sender, owner_ids=[UID, 222])
    for _ in range(4):
        await rt.collect("habr_career")
        await rt.collect("remoteok")
    warnings = [m for m in sender.sent if "не отвечает" in m["text"]]
    assert len(warnings) == 2 and {m["chat_id"] for m in warnings} == {UID, 222}  # по одному владельцу
    assert working.calls == 4
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(Vacancy)) == 4


# --- догон после простоя -------------------------------------------------------------------

async def _profile(s, user, **kw):
    p = Profile(user_id=user.id, name="QA", filters={"keywords": ["qa"]}, **kw)
    s.add(p)
    await s.flush()
    return p


async def test_catchup_batch_marked_after_downtime(sessionmaker, app_config):
    async with sessionmaker() as s:
        user = await make_user(s)
        p = await _profile(s, user, last_vacancy_id=0, delivery_mode="single")
        s.add(SourceState(source="remoteok", last_success_at=utcnow() - timedelta(hours=2)))
        await s.commit()
    sender = FakeSender()
    rt = Runtime(create_scheduler(), sessionmaker, app_config, {"remoteok": Working()}, sender)
    await rt.initial_cycle()
    assert len(sender.sent) == 1  # одна пачка, а не поштучно
    assert f"<i>{CATCHUP_NOTE}</i>" in sender.sent[0]["text"]


async def test_no_catchup_mark_after_short_restart_or_first_run(sessionmaker, app_config):
    async with sessionmaker() as s:
        user = await make_user(s)
        await _profile(s, user)  # первый запуск профиля — не «простой»
        s.add(SourceState(source="remoteok", last_success_at=utcnow() - timedelta(hours=5)))
        await s.commit()
    sender = FakeSender()
    rt = Runtime(create_scheduler(), sessionmaker, app_config, {"remoteok": Working()}, sender)
    await rt.initial_cycle()
    assert sender.sent and CATCHUP_NOTE not in sender.sent[0]["text"]

    async with sessionmaker() as s:
        (await s.get(SourceState, "remoteok")).last_success_at = utcnow() - timedelta(minutes=5)
        await s.commit()
    rt2 = Runtime(create_scheduler(), sessionmaker, app_config, {"remoteok": Working()}, FakeSender())
    assert rt2.started_at - await rt2.last_activity() < timedelta(minutes=30)


async def test_force_batch_does_not_break_quiet_defer(sessionmaker, app_config):
    async with sessionmaker() as s:
        user = await make_user(s)
        p = await _profile(s, user, quiet_from=time(0), quiet_to=time(23, 59), quiet_mode="defer")
        await add_vacancy(s)
        await s.commit()
    sender = FakeSender()
    res = await deliver_profile(p.id, sessionmaker, sender, app_config, force_batch=True)
    assert res.sent == 0 and res.queued == 1
    res = await deliver_profile(p.id, sessionmaker, sender, app_config, force_batch=True,
                                ignore_quiet=True)
    assert res.sent == 1


# --- очистка -------------------------------------------------------------------------------

async def test_cleanup_retention(sessionmaker, app_config):
    now = utcnow()
    async with sessionmaker() as s:
        user = await make_user(s, history_retention_days=30)
        p = await _profile(s, user)
        old = await add_vacancy(s, seen=now - timedelta(days=100))
        fav = await add_vacancy(s, seen=now - timedelta(days=100))
        hidden = await add_vacancy(s, seen=now - timedelta(days=100))
        very_old_hidden = await add_vacancy(s, seen=now - timedelta(days=200))
        recent = await add_vacancy(s, seen=now - timedelta(days=40))
        queued = await add_vacancy(s, seen=now - timedelta(days=40))
        for v, status in ((old, "sent"), (fav, "favorite"), (hidden, "hidden"),
                          (very_old_hidden, "hidden"), (recent, "sent"), (queued, "queued")):
            s.add(Delivery(profile_id=p.id, vacancy_id=v.id, status=status,
                           sent_at=v.first_seen_at if status != "queued" else None))
        await s.commit()
        ids = dict(old=old.id, fav=fav.id, hidden=hidden.id, vh=very_old_hidden.id,
                   recent=recent.id, queued=queued.id)
    res = await cleanup(sessionmaker, app_config, now=now)
    assert res.vacancies == 2
    async with sessionmaker() as s:
        left = set((await s.execute(select(Vacancy.id))).scalars())
        statuses = {d.vacancy_id: d.status for d in (await s.execute(select(Delivery))).scalars()}
        links = set((await s.execute(select(VacancyLink.vacancy_id))).scalars())
    assert left == {ids["fav"], ids["hidden"], ids["recent"], ids["queued"]}
    assert links == left
    # история старше 30 дней удалена, избранное/скрытое/очередь — нет
    assert statuses == {ids["fav"]: "favorite", ids["hidden"]: "hidden", ids["queued"]: "queued"}


# --- config.yaml: включение источника ----------------------------------------------------------

YAML = """sources:
  remoteok:
    title: Remote OK
    enabled: true            # комментарий
  superjob:
    enabled: false           # v2: ключ
  hr_ge:
    title: hr.ge

channels: []
"""


def test_replace_source_enabled():
    out = replace_source_enabled(YAML, "superjob", True)
    assert "    enabled: true           # v2: ключ\n" in out
    out = replace_source_enabled(out, "remoteok", False)
    assert "    enabled: false            # комментарий\n" in out
    out = replace_source_enabled(out, "hr_ge", False)
    assert "  hr_ge:\n    enabled: false\n    title: hr.ge\n" in out
    out = replace_source_enabled(out, "new_src", True)
    assert "  new_src:\n    enabled: true\n\nchannels: []" in out
    assert replace_source_enabled("a: 1\n", "x", True) == "a: 1\n\nsources:\n  x:\n    enabled: true\n"


def test_save_source_enabled_roundtrip(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(YAML, encoding="utf-8")
    save_source_enabled(path, "superjob", True)
    save_source_enabled(path, "remoteok", False)
    cfg = load_app_config(path)
    assert cfg.sources["superjob"].enabled and not cfg.sources["remoteok"].enabled


def test_make_source_reasons(app_config):
    with pytest.raises(LookupError, match="SUPERJOB_API_KEY"):
        make_source("superjob", app_config, None, None, None)
    with pytest.raises(LookupError, match="410"):
        make_source("jobs_ge", app_config, None, None, None)
    assert make_source("remoteok", app_config, None, None, None).name == "remoteok"


async def test_runtime_set_source_enabled(sessionmaker, app_config):
    async with sessionmaker() as s:
        user = await make_user(s)
        await _profile(s, user)
        await s.commit()
    rt = Runtime(create_scheduler(), sessionmaker, app_config, {"remoteok": Working()}, FakeSender(),
                 source_factory=lambda name: make_source(name, app_config, None, None, None))
    await rt.setup_jobs(initial=False)
    assert rt.scheduler.get_job("collect:remoteok")
    assert await rt.set_source_enabled("remoteok", False) is None
    assert "remoteok" not in rt.sources and rt.scheduler.get_job("collect:remoteok") is None
    assert await rt.set_source_enabled("hr_ge", True) is None
    assert rt.scheduler.get_job("collect:hr_ge")
    assert "SUPERJOB_API_KEY" in await rt.set_source_enabled("superjob", True)
    await rt.collect("remoteok")  # выключенный — тихо пропускается


# --- хендлеры ---------------------------------------------------------------------------------

class Chat7:
    def __init__(self, sm, app_config, runtime=None, config_path=None):
        self.sm, self.cfg, self.runtime, self.config_path = sm, app_config, runtime, config_path
        self.state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=UID, user_id=UID))
        self.answers: list[dict] = []
        self.docs: list[tuple[str, bytes]] = []
        self.alerts: list[str] = []
        self.skipped: dict = {}

    def message(self, text="x"):
        return Message(message_id=1, date=datetime(2026, 11, 27), chat=Chat(id=UID, type="private"),
                       from_user=TgUser(id=UID, is_bot=False, first_name="T"), text=text)

    async def run(self, fn):
        chat = self

        async def answer(_self, text, **kw):
            chat.answers.append(dict(text=text, **kw))

        async def answer_document(_self, document, **kw):
            chat.docs.append((document.filename, document.data))

        async def cb_answer(_self, text=None, show_alert=False, **kw):
            if text:
                chat.alerts.append(text)

        with patch.object(Message, "answer", answer), patch.object(Message, "edit_text", answer), \
                patch.object(Message, "answer_document", answer_document), \
                patch.object(CallbackQuery, "answer", cb_answer):
            return await fn()

    @property
    def last(self) -> str:
        return self.answers[-1]["text"]

    def buttons(self) -> dict[str, str]:
        markup = self.answers[-1].get("reply_markup")
        return {b.text: b.callback_data for row in markup.inline_keyboard for b in row} if markup else {}

    def query(self, data):
        return CallbackQuery(id="1", from_user=TgUser(id=UID, is_bot=False, first_name="T"),
                             chat_instance="c", data=data, message=self.message())

    async def press(self, label_part):
        data = next(d for t, d in self.buttons().items() if label_part in t)
        q = self.query(data)
        if data.startswith("st:"):
            return await self.run(lambda: settings_cmd.on_settings(q, self.state, self.sm, self.cfg,
                                                                   self.runtime))
        if data.startswith("ex:"):
            return await self.run(lambda: history_cmd.on_export(q, self.sm, self.cfg))
        if data.startswith("now:"):
            return await self.run(lambda: settings_cmd.on_now(q, self.sm, self.cfg, self.runtime))
        if data.startswith("src:"):
            return await self.run(lambda: settings_cmd.on_source(
                q, self.sm, self.cfg, self.config_path, self.runtime, self.skipped))
        raise AssertionError(data)

    async def cmd(self, text):
        msg = self.message(text)
        name, _, args = text.partition(" ")
        fns = {
            "/settings": lambda: settings_cmd.cmd_settings(msg, self.state, self.sm, self.cfg),
            "/pause": lambda: settings_cmd.cmd_pause(msg, self.sm, self.cfg),
            "/resume": lambda: settings_cmd.cmd_resume(msg, self.sm, self.cfg, self.runtime),
            "/now": lambda: settings_cmd.cmd_now(msg, self.sm, self.cfg, self.runtime),
            "/sources": lambda: settings_cmd.cmd_sources(msg, self.sm, self.cfg, self.skipped),
            "/history": lambda: history_cmd.cmd_history(
                msg, CommandObject(prefix="/", command="history", args=args or None), self.sm, self.cfg),
            "/export": lambda: history_cmd.cmd_export(msg, self.sm, self.cfg),
            "/export_config": lambda: history_cmd.cmd_export_config(msg, self.sm, self.cfg),
        }
        return await self.run(fns[name])

    async def text(self, text):
        msg = self.message(text)
        return await self.run(lambda: settings_cmd.on_settings_tz_text(
            msg, self.state, self.sm, self.cfg, self.runtime))


@pytest.fixture
def runtime():
    return SimpleNamespace(reschedule=AsyncMock(), collect_due=AsyncMock(),
                           deliver=AsyncMock(return_value=SimpleNamespace(sent=0)),
                           set_source_enabled=AsyncMock(return_value=None))


@pytest.fixture
def chat(sessionmaker, app_config, runtime, tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(open("config.example.yaml", encoding="utf-8").read(), encoding="utf-8")
    return Chat7(sessionmaker, app_config, runtime, path)


async def test_settings_toggles_and_timezone(chat, sessionmaker, runtime):
    await chat.cmd("/settings")
    assert "История (/history): <b>выкл</b>" in chat.last and "90 дней" in chat.last
    await chat.press("История: выкл")
    await chat.press("Экспорт: выкл")
    await chat.press("30 дн.")
    assert "История (/history): <b>вкл</b>" in chat.last and "Экспорт (/export): <b>вкл</b>" in chat.last
    assert "Хранить историю: <b>30 дней</b>" in chat.last
    await chat.press("Часовой пояс")
    await chat.press("Москва")
    assert "Москва (UTC+3)" in chat.last and runtime.reschedule.await_count == 1
    await chat.press("Часовой пояс")
    await chat.press("вручную")
    await chat.text("Mars/Olympus")
    assert "Не знаю такого" in chat.last
    await chat.text("Europe/Berlin")
    assert "Europe/Berlin" in chat.last
    async with sessionmaker() as s:
        user = await s.scalar(select(User))
    assert (user.history_enabled, user.export_enabled, user.history_retention_days,
            user.timezone) == (True, True, 30, "Europe/Berlin")


async def _delivered(sessionmaker, n=3, status="sent"):
    async with sessionmaker() as s:
        user = await s.scalar(select(User)) or await make_user(s)
        p = await _profile(s, user)
        for i in range(n):
            v = await add_vacancy(s, title=f"QA Engineer {i}" if i % 2 == 0 else f"Python Dev {i}",
                                  company="Ёлка" if i == 0 else "Acme")
            s.add(Delivery(profile_id=p.id, vacancy_id=v.id, status=status if i == 0 else "sent",
                           sent_at=utcnow() - timedelta(days=i)))
        await s.commit()
        return user


async def test_history_off_then_search(chat, sessionmaker):
    await _delivered(sessionmaker, n=3)
    await chat.cmd("/history")
    assert "История выключена" in chat.last and "/settings" in chat.last
    async with sessionmaker() as s:
        (await s.scalar(select(User))).history_enabled = True
        await s.commit()
    await chat.cmd("/history")
    assert chat.last.startswith("🗂 <b>История</b>: 3") and "Поиск: /history" in chat.last
    assert len(chat.buttons()) == 3
    await chat.cmd("/history ёлка qa")  # регистр и ё/е не важны, все слова
    assert "по запросу «ёлка qa»: 1" in chat.last and "QA Engineer 0" in chat.last
    await chat.cmd("/history golang")
    assert "Ничего не нашлось" in chat.last


async def test_tc13_export_disabled_hint(chat, sessionmaker):
    await _delivered(sessionmaker)
    await chat.cmd("/export")
    assert "Экспорт выключен" in chat.last and "/settings" in chat.last


async def test_export_csv_and_xlsx(chat, sessionmaker):
    await _delivered(sessionmaker, n=3, status="favorite")
    async with sessionmaker() as s:
        (await s.scalar(select(User))).export_enabled = True
        await s.commit()
    await chat.cmd("/export")
    await chat.press("CSV")
    await chat.press("Все присланные")
    await chat.press("7 дней")
    name, data = chat.docs[-1]
    assert name.endswith(".csv") and data.startswith("\ufeff".encode())
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig")), delimiter=";"))
    assert rows[0][:4] == ["Отправлено", "Профиль", "Статус", "Название"] and len(rows) == 4
    assert "3 строк" in chat.last

    await chat.cmd("/export")
    await chat.press("XLSX")
    await chat.press("Избранное")
    await chat.press("всё время")
    name, data = chat.docs[-1]
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(data)).active
    assert name.endswith(".xlsx") and ws.max_row == 2 and ws["C2"].value == "избранное"


async def test_export_config_roundtrip(chat, sessionmaker):
    async with sessionmaker() as s:
        user = await make_user(s)
        s.add(Profile(user_id=user.id, name="QA удалёнка",
                      filters={"keywords": ["qa", "+python"], "formats": ["remote"],
                               "salary_min": 2000, "currency": "USD"},
                      schedule_times=["09:00"], delivery_mode="single", quiet_from=time(23),
                      quiet_to=time(8), quiet_mode="silent"))
        await s.commit()
    await chat.cmd("/export_config")
    name, data = chat.docs[-1]
    assert name == "jobbot_config.yaml"
    loaded = yaml.safe_load(data.decode())
    profile = ProfileConfig.model_validate(loaded["profiles"][0])
    assert profile.keywords == ["qa", "+python"] and profile.quiet_mode == "silent"
    assert profile.schedule_times == [time(9)] and profile.user_id == UID
    assert loaded["channels"] == chat.cfg.channels


async def test_pause_resume(chat, sessionmaker, runtime):
    async with sessionmaker() as s:
        user = await make_user(s)
        await _profile(s, user)
        await s.commit()
    await chat.cmd("/pause")
    assert "на паузе" in chat.last
    await chat.cmd("/now")
    assert "сначала /resume" in chat.last
    await chat.cmd("/resume")
    assert "возобновлены" in chat.last
    runtime.deliver.assert_awaited_once()
    assert runtime.deliver.await_args.kwargs == {"force_batch": True, "note": "за время паузы",
                                                  "cap": 50}
    await chat.cmd("/resume")
    assert "и так идут" in chat.last


async def test_now_one_and_many_profiles(chat, sessionmaker, runtime):
    async with sessionmaker() as s:
        user = await make_user(s)
        await _profile(s, user)
        await s.commit()
    await chat.cmd("/now")
    runtime.collect_due.assert_awaited_once()
    assert runtime.deliver.await_args.kwargs == {"force_batch": True, "ignore_quiet": True}
    assert "Новых вакансий по профилю «QA» нет" in chat.last
    async with sessionmaker() as s:
        s.add(Profile(user_id=user.id, name="Батуми", filters={}))
        await s.commit()
    await chat.cmd("/now")
    assert chat.last == "По какому профилю искать?"
    await chat.press("Батуми")
    assert "Ищу по профилю «Батуми»" in chat.answers[-2]["text"]


async def test_sources_toggle(chat, sessionmaker, runtime):
    chat.skipped = {"superjob": "нет ключа"}
    await chat.cmd("/sources")
    assert "✅ <b>Remote OK</b>" in chat.last and "⬜ <b>SuperJob</b>" in chat.last
    await chat.press("Remote OK")
    runtime.set_source_enabled.assert_awaited_with("remoteok", False)
    assert not load_app_config(chat.config_path).sources["remoteok"].enabled
    runtime.set_source_enabled.return_value = "нет ключа SUPERJOB_API_KEY в .env"
    chat.cfg.sources["superjob"].enabled = False
    await chat.press("SuperJob")
    assert "не опрашивается: нет ключа SUPERJOB_API_KEY" in chat.alerts[-1]
    await chat.press("Telegram")
    assert "после перезапуска" in chat.alerts[-1]


def test_write_config_falls_back_when_replace_fails(tmp_path, monkeypatch):
    from pathlib import Path

    from jobbot.config_edit import write_config
    path = tmp_path / "config.yaml"
    path.write_text("old", encoding="utf-8")

    def busy(self, target):
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(Path, "replace", busy)
    write_config(path, "new")
    assert path.read_text(encoding="utf-8") == "new" and not (tmp_path / "config.yaml.tmp").exists()
