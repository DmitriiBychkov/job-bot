"""Этап 6: поштучно и предохранитель, тихий режим, кнопки под вакансией, /favorites, /hidden."""

from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User as TgUser
from sqlalchemy import func, select

from jobbot.bot import cards_cmd
from jobbot.db.models import Delivery, HiddenCompany, Profile, User, Vacancy, VacancyLink, utcnow
from jobbot.delivery.batch import SINGLE_HOURLY_LIMIT, deliver_profile
from jobbot.delivery.cards import CardLink, full_card, hidden_line
from jobbot.delivery.keyboards import batch_keyboard, card_keyboard
from jobbot.delivery.quiet import hour_bounds, in_window, quiet_state
from jobbot.scheduler import Runtime, create_scheduler

TZ = "Asia/Tbilisi"  # UTC+4
NOW = datetime(2026, 11, 27, 8, 10)  # 12:10 по Тбилиси
UID = 111


class FakeSender:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, chat_id, text, disable_notification=False, reply_markup=None,
                   preview_url=None):
        self.sent.append(dict(chat_id=chat_id, text=text, silent=disable_notification,
                              markup=reply_markup, preview=preview_url))
        return SimpleNamespace(message_id=len(self.sent))


async def seed(sm, n=3, mode="batch", quiet=None, company=lambda i: f"Co{i}", fp=lambda i: f"fp{i}"):
    async with sm() as s:
        user = User(telegram_id=UID, timezone=TZ)
        s.add(user)
        await s.flush()
        profile = Profile(user_id=user.id, name="QA", filters={"keywords": ["qa"]},
                          delivery_mode=mode)
        if quiet:
            profile.quiet_from, profile.quiet_to, profile.quiet_mode = quiet
        s.add(profile)
        await add_vacancies(s, n, company=company, fp=fp)
        await s.commit()
        return profile.id


async def add_vacancies(s, n, start=0, company=lambda i: f"Co{i}", fp=lambda i: f"fp{i}"):
    for i in range(start, start + n):
        v = Vacancy(fingerprint=fp(i), title=f"QA Engineer {i}", company=company(i),
                    first_seen_at=NOW - timedelta(minutes=n - i), published_at=NOW - timedelta(minutes=n - i))
        s.add(v)
        await s.flush()
        s.add(VacancyLink(vacancy_id=v.id, source="remoteok", url=f"https://r.com/{i}",
                          external_id=str(i)))


async def statuses(sm) -> list[str]:
    async with sm() as s:
        return [d.status for d in (await s.execute(select(Delivery).order_by(Delivery.id))).scalars()]


# --- тихий режим и часы ---------------------------------------------------------------

def test_in_window():
    assert in_window(time(23), time(8), time(2)) and in_window(time(23), time(8), time(23))
    assert not in_window(time(23), time(8), time(8)) and not in_window(time(23), time(8), time(12))
    assert in_window(time(13), time(14), time(13, 30)) and not in_window(time(13), time(14), time(14))
    assert not in_window(None, time(8), time(2)) and not in_window(time(8), time(8), time(8))


def test_quiet_state_in_user_timezone():
    p = SimpleNamespace(quiet_from=time(23), quiet_to=time(8), quiet_mode="silent")
    assert quiet_state(p, datetime(2026, 11, 27, 22, 0), TZ) == "silent"  # 02:00 Тбилиси
    assert quiet_state(p, datetime(2026, 11, 27, 8, 0), TZ) is None       # 12:00
    p.quiet_mode = None
    assert quiet_state(p, datetime(2026, 11, 27, 22, 0), TZ) == "defer"


def test_hour_bounds():
    start, end = hour_bounds(NOW, TZ)
    assert (start, end) == (datetime(2026, 11, 27, 8, 0), datetime(2026, 11, 27, 9, 0))
    start, _ = hour_bounds(datetime(2026, 11, 27, 8, 10), "Asia/Kolkata")  # UTC+5:30
    assert start == datetime(2026, 11, 27, 7, 30)


# --- карточка и кнопки -------------------------------------------------------------

def test_full_card_layout():
    v = Vacancy(title="Senior QA Engineer (Java)", company="Acme Corp", salary_from=3000,
                salary_to=4000, currency="USD", salary_period="month", work_format="remote",
                employment="full", location="Любая страна", language="en", grade="senior",
                published_at=datetime(2026, 11, 27, 10, 5), first_seen_at=NOW)
    links = [CardLink("Remote OK", "https://r.com/1"), CardLink("Telegram @chan", "https://t.me/chan/5")]
    text = full_card(v, links, ZoneInfo(TZ), "USD", 4000, ["грейд"], profile_name="QA")
    lines = text.split("\n")
    assert lines[0] == "🔹 <b>Senior QA Engineer (Java)</b> — Acme Corp"
    assert lines[1] == "💰 3 000–4 000 USD/мес • 🌍 Удалёнка • ⏱ Полная"
    assert lines[2] == "📍 Любая страна • 🗣 EN • Senior"
    assert lines[3].startswith("🗓 опубликована 27.11.2026 14:05 • источник: ")
    assert "Telegram @chan" in lines[3]
    assert lines[4] == '🔗 <a href="https://r.com/1">Открыть вакансию</a>'
    assert lines[5] == "❔ не указано: грейд"


def test_full_card_skips_unknown_and_converts():
    v = Vacancy(title="QA", salary_from=200000, currency="RUB", salary_period="month",
                first_seen_at=NOW)
    text = full_card(v, [], ZoneInfo(TZ), "USD", 2500)
    assert "≈ 2 500 USD/мес" in text and "n/a" not in text and "📍" not in text
    assert "Открыть" not in text


def test_keyboards():
    kb = card_keyboard(7)
    assert [b.text for b in kb.inline_keyboard[0]] == ["Интересно", "Скрыть", "Скрыть компанию"]
    assert card_keyboard(7, favorite=True, has_company=False).inline_keyboard[0][0].text == "⭐ В избранном"
    assert len(card_keyboard(7, has_company=False).inline_keyboard[0]) == 2
    rows = batch_keyboard([(n, 100 + n) for n in range(1, 11)]).inline_keyboard
    assert [len(r) for r in rows] == [5, 5] and rows[1][4].callback_data == "v:open:110"
    assert batch_keyboard([]) is None


def test_hidden_line():
    assert hidden_line(Vacancy(title="QA", company="Acme")) == "🙈 <s>QA</s> — Acme"


# --- режимы доставки ------------------------------------------------------------------

async def test_batch_has_number_buttons(sessionmaker, app_config):
    pid = await seed(sessionmaker, n=3)
    sender = FakeSender()
    res = await deliver_profile(pid, sessionmaker, sender, app_config, now=NOW)
    assert res.sent == 3 and len(sender.sent) == 1
    buttons = sender.sent[0]["markup"].inline_keyboard[0]
    assert [b.text for b in buttons] == ["1", "2", "3"]
    assert all(b.callback_data.startswith("v:open:") for b in buttons)
    assert sender.sent[0]["preview"] is None and not sender.sent[0]["silent"]
    assert await statuses(sessionmaker) == ["sent"] * 3


async def test_single_sends_each_with_buttons_oldest_first(sessionmaker, app_config):
    pid = await seed(sessionmaker, n=3, mode="single")
    sender = FakeSender()
    res = await deliver_profile(pid, sessionmaker, sender, app_config, now=NOW)
    assert res.sent == 3 and len(sender.sent) == 3
    assert [m["text"].split("\n")[0] for m in sender.sent] == [
        f"🔹 <b>QA Engineer {i}</b> — Co{i}" for i in range(3)]
    assert sender.sent[0]["preview"] == "https://r.com/0"
    assert [b.text for b in sender.sent[0]["markup"].inline_keyboard[0]][0] == "Интересно"


async def test_tc09_single_fuse_after_20(sessionmaker, app_config):
    pid = await seed(sessionmaker, n=25, mode="single")
    sender = FakeSender()
    res = await deliver_profile(pid, sessionmaker, sender, app_config, now=NOW)
    assert res.sent == SINGLE_HOURLY_LIMIT and res.queued == 5
    assert res.fused_until == datetime(2026, 11, 27, 9, 0)
    assert len(sender.sent) == 21 and "больше 20 вакансий за час — до 13:00" in sender.sent[-1]["text"]

    # в тот же час новые вакансии только копятся, повторного предупреждения нет
    async with sessionmaker() as s:
        await add_vacancies(s, 2, start=100)
        await s.commit()
    res = await deliver_profile(pid, sessionmaker, sender, app_config, now=NOW + timedelta(minutes=20))
    assert res.sent == 0 and res.queued == 7 and len(sender.sent) == 21

    # конец часа — остаток одной пачкой
    res = await deliver_profile(pid, sessionmaker, sender, app_config,
                                now=datetime(2026, 11, 27, 9, 0), force_batch=True)
    assert res.sent == 7 and len(sender.sent) == 22 and "7 новых вакансий" in sender.sent[-1]["text"]
    assert set(await statuses(sessionmaker)) == {"sent"}


async def test_tc10_quiet_defer_then_batch_at_end(sessionmaker, app_config):
    pid = await seed(sessionmaker, n=2, mode="single", quiet=(time(23), time(8), "defer"))
    sender = FakeSender()
    night = datetime(2026, 11, 26, 22, 0)  # 02:00 по Тбилиси
    res = await deliver_profile(pid, sessionmaker, sender, app_config, now=night)
    assert res.sent == 0 and res.queued == 2 and sender.sent == []
    assert await statuses(sessionmaker) == ["queued", "queued"]
    morning = datetime(2026, 11, 27, 4, 0)  # 08:00 — задача конца тишины
    res = await deliver_profile(pid, sessionmaker, sender, app_config, now=morning, force_batch=True)
    assert res.sent == 2 and len(sender.sent) == 1 and "2 новые вакансии" in sender.sent[0]["text"]


async def test_quiet_silent_sends_without_sound(sessionmaker, app_config):
    pid = await seed(sessionmaker, n=1, quiet=(time(23), time(8), "silent"))
    sender = FakeSender()
    await deliver_profile(pid, sessionmaker, sender, app_config, now=datetime(2026, 11, 26, 22, 0))
    assert sender.sent[0]["silent"] is True


async def test_tc11_hidden_company_dropped_from_queue_and_new(sessionmaker, app_config):
    pid = await seed(sessionmaker, n=2, quiet=(time(23), time(8), "defer"),
                     company=lambda i: "Acme LLC")
    sender = FakeSender()
    await deliver_profile(pid, sessionmaker, sender, app_config, now=datetime(2026, 11, 26, 22, 0))
    async with sessionmaker() as s:
        user = await s.scalar(select(User))
        s.add(HiddenCompany(user_id=user.id, company_normalized="acme"))
        other = Profile(user_id=user.id, name="Другой", filters={})
        s.add(other)
        await add_vacancies(s, 1, start=50, company=lambda i: "ACME")
        await s.commit()
        other_id = other.id
    res = await deliver_profile(pid, sessionmaker, sender, app_config,
                                now=datetime(2026, 11, 27, 4, 0), force_batch=True)
    assert res.sent == 0 and sender.sent == []
    assert (await deliver_profile(other_id, sessionmaker, sender, app_config, now=NOW)).sent == 0
    assert await statuses(sessionmaker) == []  # отсеянные из очереди удалены


async def test_hidden_vacancy_duplicates_not_sent(sessionmaker, app_config):
    pid = await seed(sessionmaker, n=1)
    sender = FakeSender()
    await deliver_profile(pid, sessionmaker, sender, app_config, now=NOW)
    async with sessionmaker() as s:
        d = await s.scalar(select(Delivery))
        d.status = "hidden"
        user = await s.scalar(select(User))
        other = Profile(user_id=user.id, name="Другой", filters={})
        s.add(other)
        # та же вакансия заново (после окна дедупликации — новая запись с тем же отпечатком)
        await add_vacancies(s, 1, start=500, fp=lambda i: "fp0")
        await s.commit()
        other_id = other.id
    assert (await deliver_profile(pid, sessionmaker, sender, app_config, now=NOW)).sent == 0
    assert (await deliver_profile(other_id, sessionmaker, sender, app_config, now=NOW)).sent == 0


# --- планировщик ---------------------------------------------------------------------

class FakeSource:
    name, title = "remoteok", "Remote OK"

    def __init__(self, raws):
        self.raws = raws

    async def fetch(self, since, query):
        return self.raws


async def test_runtime_single_after_collect_and_fuse_job(sessionmaker, app_config):
    from jobbot.sources.base import RawVacancy
    pid = await seed(sessionmaker, n=0, mode="single")
    raws = [RawVacancy(source="remoteok", url=f"https://r.com/x{i}", title=f"QA {i}",
                       company=f"C{i}", external_id=f"x{i}", published_at=utcnow()) for i in range(22)]
    sender = FakeSender()
    rt = Runtime(create_scheduler(), sessionmaker, app_config, {"remoteok": FakeSource(raws)}, sender)
    await rt.collect("remoteok")
    assert len(sender.sent) == 21  # 20 карточек + предупреждение
    job = rt.scheduler.get_job(f"deliver:fuse:{pid}")
    assert job is not None and job.kwargs == {"force_batch": True}
    await rt.setup_jobs(initial=False)  # перепланирование не теряет задачу конца часа
    assert rt.scheduler.get_job(f"deliver:fuse:{pid}") is not None


async def test_runtime_quiet_defer_cron_job(sessionmaker, app_config):
    pid = await seed(sessionmaker, n=0, quiet=(time(23), time(8), "defer"))
    rt = Runtime(create_scheduler(), sessionmaker, app_config, {}, FakeSender())
    await rt.setup_jobs(now=datetime(2026, 11, 27, 8, 0, tzinfo=UTC), initial=False)
    job = rt.scheduler.get_job(f"deliver:quiet:{pid}")
    assert job is not None and job.kwargs == {"force_batch": True}
    assert "hour='8'" in repr(job.trigger) and "Asia/Tbilisi" in repr(job.trigger)


# --- кнопки (хендлеры) ---------------------------------------------------------------------

class Chat6:
    def __init__(self, sm, app_config):
        self.sm, self.cfg = sm, app_config
        self.answers: list[dict] = []
        self.edits: list[dict] = []
        self.alerts: list[str] = []

    def message(self, text="x"):
        return Message(message_id=1, date=datetime(2026, 11, 27), chat=Chat(id=UID, type="private"),
                       from_user=TgUser(id=UID, is_bot=False, first_name="T"), text=text)

    async def _call(self, fn):
        chat = self

        async def answer(_self, text, **kw):
            chat.answers.append(dict(text=text, **kw))
            return SimpleNamespace(chat=SimpleNamespace(id=UID), message_id=len(chat.answers))

        async def edit_text(_self, text, **kw):
            chat.edits.append(dict(text=text, **kw))

        async def edit_markup(_self, reply_markup=None, **kw):
            chat.edits.append(dict(markup=reply_markup))

        async def cb_answer(_self, text=None, show_alert=False, **kw):
            if text:
                chat.alerts.append(text)

        with patch.object(Message, "answer", answer), patch.object(Message, "edit_text", edit_text), \
                patch.object(Message, "edit_reply_markup", edit_markup), \
                patch.object(CallbackQuery, "answer", cb_answer):
            return await fn()

    async def press(self, data):
        q = CallbackQuery(id="1", from_user=TgUser(id=UID, is_bot=False, first_name="T"),
                          chat_instance="c", data=data, message=self.message())
        handler = next(h for prefix, h in (
            ("v:open:", cards_cmd.on_open), ("v:fav:", cards_cmd.on_favorite),
            ("v:hco:", cards_cmd.on_hide_company), ("v:undo:", cards_cmd.on_undo_company),
            ("v:hide:", cards_cmd.on_hide), ("hc:del:", cards_cmd.on_unhide)) if data.startswith(prefix))
        return await self._call(lambda: handler(q, self.sm, self.cfg))

    async def command(self, name):
        fn = {"/favorites": cards_cmd.cmd_favorites, "/hidden": cards_cmd.cmd_hidden}[name]
        return await self._call(lambda: fn(self.message(name), self.sm, self.cfg))


@pytest.fixture
async def delivered(sessionmaker, app_config):
    pid = await seed(sessionmaker, n=2)
    await deliver_profile(pid, sessionmaker, FakeSender(), app_config, now=NOW)
    async with sessionmaker() as s:
        return [d.id for d in (await s.execute(select(Delivery).order_by(Delivery.id))).scalars()]


async def test_open_from_batch_and_favorite_toggle(sessionmaker, app_config, delivered):
    chat = Chat6(sessionmaker, app_config)
    did = delivered[0]
    await chat.press(f"v:open:{did}")
    card = chat.answers[-1]
    assert card["text"].startswith("🔹 <b>QA Engineer")
    assert [b.text for b in card["reply_markup"].inline_keyboard[0]] == [
        "Интересно", "Скрыть", "Скрыть компанию"]

    await chat.press(f"v:fav:{did}")
    assert chat.edits[-1]["markup"].inline_keyboard[0][0].text == "⭐ В избранном"
    assert "Добавлено в избранное" in chat.alerts
    await chat.command("/favorites")
    assert chat.answers[-1]["text"].startswith("⭐ <b>Избранное</b>: 1")
    assert chat.answers[-1]["reply_markup"].inline_keyboard[0][0].callback_data == f"v:open:{did}"

    await chat.press(f"v:fav:{did}")  # повторно — убрать
    assert chat.edits[-1]["markup"].inline_keyboard[0][0].text == "Интересно"
    await chat.command("/favorites")
    assert "Избранное пусто" in chat.answers[-1]["text"]


async def test_hide_collapses_message(sessionmaker, app_config, delivered):
    chat = Chat6(sessionmaker, app_config)
    await chat.press(f"v:hide:{delivered[1]}")
    assert chat.edits[-1]["text"].startswith("🙈 <s>QA Engineer") and chat.edits[-1]["reply_markup"] is None
    assert await statuses(sessionmaker) == ["sent", "hidden"]


async def test_hide_company_undo_and_hidden_list(sessionmaker, app_config, delivered):
    chat = Chat6(sessionmaker, app_config)
    await chat.press(f"v:hco:{delivered[0]}")
    msg = chat.answers[-1]
    assert "Компания <b>Co" in msg["text"] and "скрыта во всех профилях" in msg["text"]
    undo = msg["reply_markup"].inline_keyboard[0][0]
    assert undo.text == "Отменить"
    await chat.press(undo.callback_data)
    assert "снова показывается" in chat.edits[-1]["text"]
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(HiddenCompany)) == 0

    # после 30 с отменить нельзя — только через /hidden
    await chat.press(f"v:hco:{delivered[0]}")
    undo = chat.answers[-1]["reply_markup"].inline_keyboard[0][0].callback_data
    async with sessionmaker() as s:
        h = await s.scalar(select(HiddenCompany))
        h.created_at = utcnow() - timedelta(seconds=31)
        await s.commit()
    await chat.press(undo)
    assert any("Время на отмену вышло" in a for a in chat.alerts)
    await chat.command("/hidden")
    buttons = chat.answers[-1]["reply_markup"].inline_keyboard
    assert buttons[0][0].text.startswith("↩ Co")
    await chat.press(buttons[0][0].callback_data)
    assert "Скрытых компаний нет" in chat.edits[-1]["text"]


async def test_buttons_of_other_user_rejected(sessionmaker, app_config, delivered):
    chat = Chat6(sessionmaker, app_config)
    async with sessionmaker() as s:
        stranger = User(telegram_id=999)
        s.add(stranger)
        await s.flush()
        p = Profile(user_id=stranger.id, name="Чужой", filters={})
        s.add(p)
        await s.flush()
        v = await s.scalar(select(Vacancy))
        d = Delivery(profile_id=p.id, vacancy_id=v.id, status="sent")
        s.add(d)
        await s.commit()
        foreign = d.id
    for action in ("v:open:", "v:fav:", "v:hide:"):
        await chat.press(f"{action}{foreign}")
    assert chat.alerts.count("Вакансия не найдена") == 3
    await chat.press("v:fav:abc")
    assert chat.alerts[-1] == "Вакансия не найдена"
