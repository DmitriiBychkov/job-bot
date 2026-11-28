"""Мастер профиля, /profiles и выбор часового пояса — через хендлеры с фальшивым чатом."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, User as TgUser
from sqlalchemy import func, select

from jobbot.bot import handlers, profiles_cmd, wizard
from jobbot.db.models import Delivery, Profile, User, Vacancy, VacancyLink, utcnow
from jobbot.profiles import (
    apply_draft,
    draft_from_profile,
    empty_draft,
    parse_date,
    parse_interval,
    parse_salary,
    parse_times,
    summary_text,
    trial_search,
)

UID = 111


class FakeChat:
    """Хранит, что бот показал последним, и умеет «нажимать» кнопки."""

    def __init__(self, sessionmaker, app_config, runtime=None):
        self.sm, self.cfg, self.runtime = sessionmaker, app_config, runtime
        self.state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=UID, user_id=UID))
        self.texts: list[str] = []
        self.markup = None
        self.alerts: list[str] = []

    def _record(self, *args, **kwargs):
        self.texts.append(args[0] if args else kwargs.get("text"))
        if "reply_markup" in kwargs:  # сообщение без клавиатуры не убирает кнопки предыдущего
            self.markup = kwargs["reply_markup"]
        return SimpleNamespace(message_id=len(self.texts), html_text=self.texts[-1])

    def message(self, text: str) -> Message:
        return Message(message_id=1, date=datetime(2026, 11, 27),
                       chat=Chat(id=UID, type="private"),
                       from_user=TgUser(id=UID, is_bot=False, first_name="T"), text=text)

    def patches(self):
        async def answer(_self, *a, **kw):
            return self._record(*a, **kw)

        async def edit(_self, *a, **kw):
            return self._record(*a, **kw)

        async def cb_answer(_self, text=None, show_alert=False, **kw):
            if text:
                self.alerts.append(text)

        return (patch.object(Message, "answer", answer), patch.object(Message, "edit_text", edit),
                patch.object(CallbackQuery, "answer", cb_answer))

    async def run(self, coro_fn):
        p1, p2, p3 = self.patches()
        with p1, p2, p3:
            return await coro_fn()

    async def send(self, text: str):
        msg = self.message(text)
        if text == "/new":
            return await self.run(lambda: wizard.cmd_new(msg, self.state, self.cfg))
        if text == "/start":
            return await self.run(lambda: handlers.cmd_start(msg, self.state, self.sm, self.cfg))
        if text == "/profiles":
            return await self.run(lambda: profiles_cmd.cmd_profiles(msg, self.sm, self.cfg))
        st = await self.state.get_state()
        if st == handlers.TzInput.waiting.state:
            return await self.run(lambda: handlers.on_timezone_text(msg, self.state, self.sm, self.cfg))
        return await self.run(lambda: wizard.on_text(msg, self.state, self.cfg))

    def buttons(self) -> dict[str, str]:
        if self.markup is None:
            return {}
        result: dict[str, str] = {}
        for row in self.markup.inline_keyboard:
            for b in row:
                result.setdefault(b.text, b.callback_data)  # одинаковые подписи — первая
        return result

    async def press(self, label_part: str):
        matches = [d for t, d in self.buttons().items() if label_part in t]
        assert matches, f"нет кнопки «{label_part}» среди {list(self.buttons())}"
        data = matches[0]
        query = CallbackQuery(id="1", from_user=TgUser(id=UID, is_bot=False, first_name="T"),
                              chat_instance="c", data=data, message=self.message("x"))
        if data.startswith("wz:"):
            fn = lambda: wizard.on_callback(query, self.state, self.cfg, self.sm, self.runtime)
        elif data.startswith("pf:"):
            fn = lambda: profiles_cmd.on_profiles_callback(query, self.state, self.sm, self.cfg,
                                                           self.runtime)
        else:
            fn = lambda: handlers.on_timezone(query, self.state, self.sm, self.cfg)
        return await self.run(fn)

    @property
    def last(self) -> str:
        return self.texts[-1]


@pytest.fixture
def runtime():
    return SimpleNamespace(reschedule=AsyncMock(), deliver_soon=AsyncMock(),
                           ensure_collected=AsyncMock())


@pytest.fixture
def chat(sessionmaker, app_config, runtime):
    return FakeChat(sessionmaker, app_config, runtime)


async def profiles(sm) -> list[Profile]:
    async with sm() as s:
        return list((await s.execute(select(Profile).order_by(Profile.id))).scalars())


# --- разбор ввода -------------------------------------------------------------

def test_parsers():
    assert parse_salary("2500") == (2500, None)
    assert parse_salary("2 500 usd") == (2500, "USD")
    assert parse_salary("200000 руб") == (200000, "RUB")
    assert parse_salary("3k $") == (3000, "USD")
    assert parse_salary("много") is None
    assert parse_date("01.11.2026").isoformat() == "2026-11-01"
    assert parse_date("2026-11-01") is None
    assert parse_times("18:00, 9:00") == ["09:00", "18:00"]
    assert parse_times("25:00") is None
    assert parse_times("9") == ["09:00"]
    assert parse_times("утром") is None
    assert parse_interval("23:00-08:00") == ("23:00", "08:00")
    assert parse_interval("23:00") is None
    assert parse_interval("10:00-10:00") is None


def test_draft_roundtrip():
    draft = empty_draft()
    draft.update(name="QA", schedule_times=["09:00"], quiet_from="23:00", quiet_to="08:00",
                 quiet_mode="silent", strict_unknown=True)
    draft["filters"].update(keywords=["qa"], grades=["senior"], salary_min=2500)
    p = Profile()
    apply_draft(p, draft)
    back = draft_from_profile(p)
    assert back["filters"]["keywords"] == ["qa"] and back["schedule_times"] == ["09:00"]
    assert (back["quiet_from"], back["quiet_to"], back["quiet_mode"]) == ("23:00", "08:00", "silent")
    assert back["strict_unknown"] is True


def test_summary_text(app_config):
    draft = empty_draft()
    draft["name"] = "QA <удалёнка>"
    draft["filters"].update(keywords=["qa"], grades=["senior", "lead"], salary_min=2500,
                            max_age_hours=72, sources=["remoteok"])
    text = summary_text(draft, app_config)
    assert "QA &lt;удалёнка&gt;" in text
    assert "Senior, Lead" in text and "от 2 500 USD/мес" in text
    assert "за 3 дня" in text and "Remote OK" in text and "каждые 1 ч" in text


def test_every_step_renders(app_config):
    draft = empty_draft()
    for step in wizard.STEPS:
        text, markup = wizard.render_step(step, draft, app_config)
        labels = [b.text for row in markup.inline_keyboard for b in row]
        assert "Пропустить" in labels and "⬅️ Назад" in labels and "✖️ Отмена" in labels
        assert all(len(b.callback_data.encode()) <= 64 for row in markup.inline_keyboard for b in row)


# --- мастер целиком -----------------------------------------------------------

async def test_full_wizard_creates_profile(chat, sessionmaker, runtime):
    await chat.send("/new")
    assert "Шаг 1/14" in chat.last
    await chat.send("QA удалёнка")
    assert "Шаг 2/14" in chat.last
    await chat.press("Только в названии")
    await chat.send("qa, тестировщик, +remote")
    await chat.send("стажёр, геймдев")                 # 3 исключения
    await chat.press("Senior")                          # 4 грейд
    await chat.press("Lead")
    await chat.press("Готово")
    await chat.press("Удалёнка")                        # 5 формат
    await chat.press("Готово")
    await chat.press("Батуми")                          # 6 локация
    await chat.send("Ереван")
    assert "Батуми, Ереван" in chat.last
    await chat.press("Готово")
    await chat.send("2500")                             # 7 зарплата
    await chat.press("GEL")
    await chat.press("Без зарплаты: показывать")
    assert "скрывать" in chat.last
    await chat.press("Готово")
    await chat.press("Английский")                      # 8 язык
    await chat.press("Готово")
    await chat.press("Пропустить")                      # 9 занятость
    await chat.press("3 дня")                           # 10 давность → дальше сама
    assert "Шаг 11/14" in chat.last
    await chat.press("Готово")                          # 11 источники — все
    await chat.send("09:00, 18:00")                     # 12 частота
    await chat.press("Поштучно")                        # 13 доставка
    assert "следующей версии" not in chat.last          # 14 тихий режим — уже работает
    await chat.send("23:00-08:00")
    await chat.press("Без звука")
    await chat.press("Готово")
    assert "Сводка профиля" in chat.last
    await chat.press("Строгий режим")
    assert "Строгий режим: вкл" in chat.last
    await chat.press("Сохранить")
    assert "сохранён и включён" in chat.last

    [p] = await profiles(sessionmaker)
    f = p.filters
    assert p.name == "QA удалёнка" and p.enabled and not p.managed_by_config
    assert f["keywords"] == ["qa", "тестировщик", "+remote"] and f["search_in"] == "title"
    assert f["exclude"] == ["стажёр", "геймдев"]
    assert f["grades"] == ["senior", "lead"] and f["formats"] == ["remote"]
    assert f["locations"] == ["Батуми", "Ереван"]
    assert f["salary_min"] == 2500 and f["currency"] == "GEL" and f["show_no_salary"] is False
    assert f["languages"] == ["en"] and "employment" not in f and f["max_age_hours"] == 72
    assert p.schedule_times == ["09:00", "18:00"] and p.delivery_mode == "single"
    assert str(p.quiet_from) == "23:00:00" and p.quiet_mode == "silent" and p.strict_unknown
    runtime.reschedule.assert_awaited_once()
    runtime.deliver_soon.assert_awaited_once_with(p.id)
    assert await chat.state.get_state() is None


async def test_skip_everything_gives_default_profile(chat, sessionmaker):
    await chat.send("/new")
    for _ in wizard.STEPS:
        await chat.press("Пропустить")
    assert "Сводка профиля" in chat.last
    await chat.press("Сохранить")
    [p] = await profiles(sessionmaker)
    assert p.name == "Профиль 1" and p.interval_min == 60 and p.delivery_mode == "batch"
    assert p.filters == {"search_in": "all", "currency": "USD", "show_no_salary": True}


async def test_back_and_cancel(chat, sessionmaker):
    await chat.send("/new")
    await chat.send("X")
    await chat.press("Назад")
    assert "Шаг 1/14" in chat.last and "Сейчас: <b>X</b>" in chat.last
    await chat.press("Отмена")
    assert "отменено" in chat.last
    assert await profiles(sessionmaker) == []
    assert await chat.state.get_state() is None


async def test_bad_input_keeps_step(chat):
    await chat.send("/new")
    await chat.send("Имя")
    await chat.send("Имя")  # keywords — ок
    await chat.press("Пропустить")  # exclude
    await chat.send("текст на шаге грейда")
    assert "кнопками" in chat.last
    for _ in range(3):
        await chat.press("Пропустить")  # грейд, формат, локация
    await chat.send("много денег")
    assert "Не понял сумму" in chat.last


async def test_stale_button_ignored(chat):
    await chat.send("/new")
    old_buttons = chat.buttons()
    await chat.send("Имя")
    chat.markup = type("M", (), {"inline_keyboard": [[SimpleNamespace(
        text="old", callback_data=old_buttons["Пропустить"])]]})()
    await chat.press("old")
    assert "Этот шаг уже пройден" in chat.alerts


async def test_duplicate_name_rejected(chat, sessionmaker):
    async with sessionmaker() as s:
        u = User(telegram_id=UID)
        s.add(u)
        await s.flush()
        s.add(Profile(user_id=u.id, name="QA"))
        await s.commit()
    await chat.send("/new")
    await chat.send("QA")
    for _ in wizard.STEPS[1:]:
        await chat.press("Пропустить")
    await chat.press("Сохранить")
    assert any("уже есть" in a for a in chat.alerts)
    assert len(await profiles(sessionmaker)) == 1


# --- пробный поиск ------------------------------------------------------------

async def seed_vacancies(sm, n_qa=3):
    async with sm() as s:
        now = utcnow()
        for i in range(n_qa):
            v = Vacancy(fingerprint=f"q{i}", title=f"QA Engineer {i}", company=f"C{i}",
                        published_at=now - timedelta(hours=1 + i), first_seen_at=now)
            s.add(v)
            await s.flush()
            s.add(VacancyLink(vacancy_id=v.id, source="remoteok", url=f"https://r/{i}",
                              external_id=str(i)))
        s.add(Vacancy(fingerprint="old", title="QA Old", published_at=now - timedelta(days=3),
                      first_seen_at=now))
        s.add(Vacancy(fingerprint="dev", title="Developer", published_at=now, first_seen_at=now))
        await s.commit()


async def test_trial_search_counts_24h(sessionmaker):
    await seed_vacancies(sessionmaker, n_qa=5)
    draft = empty_draft()
    draft["filters"]["keywords"] = ["qa"]
    async with sessionmaker() as s:
        user = User(telegram_id=UID)
        s.add(user)
        await s.commit()
        result = await trial_search(s, user, draft)
    assert result.total == 5 and len(result.examples) == 3
    assert result.examples[0][0].title == "QA Engineer 0"  # свежие первыми


async def test_trial_in_wizard_suggests_single(chat, sessionmaker, runtime):
    await seed_vacancies(sessionmaker, n_qa=2)
    await chat.send("/new")
    await chat.send("QA")
    await chat.send("qa")
    for _ in wizard.STEPS[2:]:
        await chat.press("Пропустить")
    await chat.press("Пробный поиск")
    runtime.ensure_collected.assert_awaited()
    assert "подошло бы <b>2</b>" in chat.last and "QA Engineer 0" in chat.last
    assert "поштучно" in chat.last
    await chat.press("Переключить на «поштучно»")
    assert "Доставка: Поштучно" in chat.last


async def test_edit_from_summary_menu(chat, sessionmaker):
    await chat.send("/new")
    for _ in wizard.STEPS:
        await chat.press("Пропустить")
    await chat.press("Изменить шаг")
    await chat.press("Грейд")
    await chat.press("Junior")
    await chat.press("Готово")
    assert "Сводка профиля" in chat.last and "Грейд: Junior" in chat.last


# --- /profiles ----------------------------------------------------------------

async def make_profile(sm, name="QA", **kw) -> int:
    async with sm() as s:
        user = await s.scalar(select(User).where(User.telegram_id == UID))
        if user is None:
            user = User(telegram_id=UID)
            s.add(user)
            await s.flush()
        p = Profile(user_id=user.id, name=name, filters={"keywords": ["qa"]}, **kw)
        s.add(p)
        await s.commit()
        return p.id


async def test_profiles_list_toggle_dup_delete(chat, sessionmaker, runtime):
    await chat.send("/profiles")
    assert "Профилей пока нет" in chat.last

    pid = await make_profile(sessionmaker)
    await chat.send("/profiles")
    assert "🟢 <b>QA</b>" in chat.last

    await chat.press("🟢 QA")
    assert "⏸ <b>QA</b>" in chat.last
    runtime.reschedule.assert_awaited()

    await chat.press("📄")
    names = [p.name for p in await profiles(sessionmaker)]
    assert names == ["QA", "QA (копия)"]
    copy = (await profiles(sessionmaker))[1]
    assert copy.filters == {"keywords": ["qa"]} and not copy.enabled

    async with sessionmaker() as s:
        s.add(Vacancy(fingerprint="v", title="QA", first_seen_at=utcnow()))
        await s.flush()
        s.add(Delivery(profile_id=pid, vacancy_id=1, status="sent"))
        await s.commit()
    await chat.press("🗑")
    assert "Удалить профиль <b>QA</b>?" in chat.last
    await chat.press("Да, удалить")
    assert [p.name for p in await profiles(sessionmaker)] == ["QA (копия)"]
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(Delivery)) == 0


async def test_profiles_edit_opens_summary_and_saves(chat, sessionmaker, runtime):
    pid = await make_profile(sessionmaker, managed_by_config=True)
    await chat.send("/profiles")
    await chat.press("✏️")
    assert "Сводка профиля" in chat.last and "Ключевые слова: qa" in chat.last
    await chat.press("Изменить шаг")
    await chat.press("Ключевые слова")
    await chat.send("tester")
    assert "Сводка профиля" in chat.last
    await chat.press("Сохранить")
    assert "сохранён." in chat.last
    async with sessionmaker() as s:
        p = await s.get(Profile, pid)
    assert p.filters["keywords"] == ["tester"] and p.managed_by_config is False
    runtime.deliver_soon.assert_not_awaited()


async def test_profiles_foreign_profile_denied(chat, sessionmaker):
    async with sessionmaker() as s:
        other = User(telegram_id=999)
        s.add(other)
        await s.flush()
        s.add(Profile(user_id=other.id, name="Чужой"))
        await s.commit()
    chat.markup = type("M", (), {"inline_keyboard": [[SimpleNamespace(
        text="x", callback_data="pf:delok:1")]]})()
    await chat.press("x")
    assert "Профиль не найден" in chat.alerts
    assert len(await profiles(sessionmaker)) == 1


# --- /start и часовой пояс ----------------------------------------------------

async def test_start_asks_timezone_then_wizard(chat, sessionmaker):
    await chat.send("/start")
    assert "часовой пояс" in chat.last
    await chat.press("Москва")
    assert "Шаг 1/14" in chat.last  # профилей нет — мастер
    async with sessionmaker() as s:
        user = await s.scalar(select(User))
    assert user.timezone == "Europe/Moscow" and user.timezone_confirmed

    await chat.send("/start")  # второй раз пояс не спрашивает
    assert "часовой пояс" not in chat.last


async def test_start_manual_timezone(chat, sessionmaker):
    await make_profile(sessionmaker)
    await chat.send("/start")
    await chat.press("ввести вручную")
    await chat.send("Mars/Base")
    assert "Не знаю" in chat.last
    await chat.send("Europe/Berlin")
    assert "Профилей поиска: 1" in chat.last
    async with sessionmaker() as s:
        assert (await s.scalar(select(User))).timezone == "Europe/Berlin"
