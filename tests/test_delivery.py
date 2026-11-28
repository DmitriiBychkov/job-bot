from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from sqlalchemy import func, select

from jobbot.db.models import Delivery, Profile, User, Vacancy, VacancyLink
from jobbot.delivery.batch import deliver_profile
from jobbot.delivery.cards import (
    MAX_MESSAGE_LEN,
    CardLink,
    build_batch_messages,
    compact_card,
    format_salary,
)
from jobbot.delivery.sender import Sender

TZ = ZoneInfo("Asia/Tbilisi")
NOW = datetime(2026, 11, 27, 12, 0)


async def deliver_n(*args, **kwargs) -> int:
    """Сколько вакансий отправлено."""
    return (await deliver_profile(*args, **kwargs)).sent


class FakeSender:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send(self, chat_id, text, disable_notification=False, **kw):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent))


# --- карточки --------------------------------------------------------------

def vac(**kw) -> Vacancy:
    base = dict(id=1, title="Senior QA Engineer", fingerprint="f", first_seen_at=NOW)
    return Vacancy(**{**base, **kw})


def test_format_salary():
    assert format_salary(vac(salary_from=3000, salary_to=4000, currency="USD",
                             salary_period="month")) == "3 000–4 000 USD/мес"
    assert format_salary(vac(salary_from=200000, currency="RUB")) == "от 200 000 RUB"
    assert format_salary(vac(salary_to=5000, currency="EUR", salary_period="year")) == "до 5 000 EUR/год"
    assert format_salary(vac(salary_from=10, salary_to=10, currency="USD")) == "10 USD"
    assert format_salary(vac()) is None


def test_compact_card_full():
    v = vac(company="Acme <Corp>", salary_from=3000, salary_to=4000, currency="USD",
            salary_period="month", work_format="remote", location="Worldwide",
            published_at=datetime(2026, 11, 27, 10, 5))
    card = compact_card(1, v, [CardLink("Remote OK", "https://remoteok.com/j/1"),
                               CardLink("Telegram-каналы", "https://t.me/c/5")], TZ)
    line1, line2 = card.split("\n")
    assert line1 == '1. <a href="https://remoteok.com/j/1"><b>Senior QA Engineer</b></a> — Acme &lt;Corp&gt;'
    assert "💰 3 000–4 000 USD/мес" in line2
    assert "🌍 Удалёнка" in line2 and "📍 Worldwide" in line2
    assert "🗓 27.11.2026 14:05" in line2  # UTC+4
    assert '<a href="https://t.me/c/5">Telegram-каналы</a>' in line2


def test_compact_card_unknown_fields_hidden():
    card = compact_card(2, vac(), [], TZ)
    assert "💰" not in card and "🌍" not in card and "📍" not in card and "n/a" not in card
    assert "🗓 27.11.2026 16:00" in card  # дата публикации неизвестна → первое обнаружение


def test_batch_messages_split_by_10():
    cards = [(i, f"{i}. card") for i in range(1, 26)]
    msgs = build_batch_messages("QA", cards)
    assert [len(ids) for _, ids in msgs] == [10, 10, 5]
    assert msgs[0][0].startswith("🔎 <b>QA</b>: 25 новых вакансий (1/3)")


def test_batch_messages_respect_4096():
    cards = [(i, "x" * 1500) for i in range(5)]
    msgs = build_batch_messages("QA", cards)
    assert all(len(text) <= MAX_MESSAGE_LEN for text, _ in msgs)
    assert sum(len(ids) for _, ids in msgs) == 5


def test_batch_header_plural():
    assert "1 новая вакансия" in build_batch_messages("P", [(1, "c")])[0][0]
    assert "3 новые вакансии" in build_batch_messages("P", [(i, "c") for i in range(3)])[0][0]


# --- deliver_profile -------------------------------------------------------

async def seed(sessionmaker, keywords=("qa",), paused=False, n_extra=0):
    async with sessionmaker() as s:
        user = User(telegram_id=111, timezone="Asia/Tbilisi", paused=paused)
        s.add(user)
        await s.flush()
        profile = Profile(user_id=user.id, name="QA", filters={"keywords": list(keywords)})
        s.add(profile)
        rows = [("QA Engineer", "Acme"), ("Backend Developer", "Beta"), ("Aquarium keeper", "Fish")]
        rows += [(f"QA #{i}", f"C{i}") for i in range(n_extra)]
        for i, (title, company) in enumerate(rows):
            v = Vacancy(fingerprint=str(i), title=title, company=company,
                        first_seen_at=NOW - timedelta(minutes=i),
                        published_at=NOW - timedelta(minutes=i))
            s.add(v)
            await s.flush()
            s.add(VacancyLink(vacancy_id=v.id, source="remoteok", url=f"https://r.com/{i}",
                              external_id=str(i)))
        await s.commit()
        return profile.id


async def test_deliver_sends_matches_once(sessionmaker, app_config):
    pid = await seed(sessionmaker)
    sender = FakeSender()
    assert await deliver_n(pid, sessionmaker, sender, app_config, now=NOW) == 1
    assert len(sender.sent) == 1
    chat_id, text = sender.sent[0]
    assert chat_id == 111
    assert "QA Engineer" in text and "Aquarium" not in text and "Backend" not in text
    assert 'источник: <a href="https://r.com/0">Remote OK</a>' in text

    # повторный запуск — ничего нового, дублей нет
    assert await deliver_n(pid, sessionmaker, sender, app_config,
                                 now=NOW + timedelta(hours=1)) == 0
    assert len(sender.sent) == 1
    async with sessionmaker() as s:
        d = (await s.execute(select(Delivery))).scalars().all()
        p = await s.get(Profile, pid)
    assert len(d) == 1 and d[0].status == "sent" and d[0].message_id == 1
    assert p.last_delivered_at == NOW  # время последней реальной отправки


async def test_deliver_new_vacancy_after_previous_run(sessionmaker, app_config):
    pid = await seed(sessionmaker)
    sender = FakeSender()
    await deliver_n(pid, sessionmaker, sender, app_config, now=NOW)
    async with sessionmaker() as s:
        v = Vacancy(fingerprint="new", title="QA Lead", first_seen_at=NOW + timedelta(minutes=30))
        s.add(v)
        await s.commit()
    assert await deliver_n(pid, sessionmaker, sender, app_config,
                                 now=NOW + timedelta(hours=1)) == 1
    assert "QA Lead" in sender.sent[-1][1]


async def test_deliver_first_run_limit_50(sessionmaker, app_config):
    pid = await seed(sessionmaker, n_extra=60)
    sender = FakeSender()
    assert await deliver_n(pid, sessionmaker, sender, app_config, now=NOW) == 50
    assert len(sender.sent) == 5  # по 10 в сообщении


async def test_deliver_skips_paused_and_disabled(sessionmaker, app_config):
    pid = await seed(sessionmaker, paused=True)
    sender = FakeSender()
    assert await deliver_n(pid, sessionmaker, sender, app_config, now=NOW) == 0
    async with sessionmaker() as s:
        user = await s.scalar(select(User))
        user.paused = False
        (await s.get(Profile, pid)).enabled = False
        await s.commit()
    assert await deliver_n(pid, sessionmaker, sender, app_config, now=NOW) == 0
    assert await deliver_n(9999, sessionmaker, sender, app_config, now=NOW) == 0
    assert sender.sent == []


async def test_deliver_nothing_matched_updates_timestamp(sessionmaker, app_config):
    pid = await seed(sessionmaker, keywords=("golang",))
    sender = FakeSender()
    assert await deliver_n(pid, sessionmaker, sender, app_config, now=NOW) == 0
    async with sessionmaker() as s:
        assert (await s.get(Profile, pid)).last_vacancy_id == 3  # всё рассмотрено
        assert await s.scalar(select(func.count()).select_from(Delivery)) == 0


async def test_first_run_archive_not_sent_later(sessionmaker, app_config):
    pid = await seed(sessionmaker, n_extra=60)
    sender = FakeSender()
    assert await deliver_n(pid, sessionmaker, sender, app_config, now=NOW) == 50
    # остаток сверх 50 — архив: во второй запуск не приходит
    assert await deliver_n(pid, sessionmaker, sender, app_config,
                                 now=NOW + timedelta(hours=1)) == 0
    assert len(sender.sent) == 5


async def test_filtered_out_not_rechecked_but_new_sent(sessionmaker, app_config):
    pid = await seed(sessionmaker)
    sender = FakeSender()
    await deliver_n(pid, sessionmaker, sender, app_config, now=NOW)
    async with sessionmaker() as s:
        s.add(Vacancy(fingerprint="n1", title="Backend", first_seen_at=NOW - timedelta(days=1)))
        s.add(Vacancy(fingerprint="n2", title="QA Analyst", first_seen_at=NOW - timedelta(days=1)))
        await s.commit()
    # first_seen_at в прошлом не мешает: важен порядок записи (id)
    assert await deliver_n(pid, sessionmaker, sender, app_config, now=NOW) == 1
    assert "QA Analyst" in sender.sent[-1][1]


# --- Sender ----------------------------------------------------------------

async def test_sender_waits_retry_after(monkeypatch):
    sleeps = []

    async def fake_sleep(sec):
        sleeps.append(sec)

    monkeypatch.setattr("jobbot.delivery.sender.asyncio.sleep", fake_sleep)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[
        TelegramRetryAfter(method=SendMessage(chat_id=1, text="x"), message="flood", retry_after=7),
        SimpleNamespace(message_id=42),
    ]))
    msg = await Sender(bot, min_gap=0).send(1, "hi")
    assert msg.message_id == 42
    assert 7 in sleeps
    assert bot.send_message.await_count == 2


async def test_sender_throttles_per_chat(monkeypatch):
    sleeps = []

    async def fake_sleep(sec):
        sleeps.append(sec)

    monkeypatch.setattr("jobbot.delivery.sender.asyncio.sleep", fake_sleep)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)))
    sender = Sender(bot, min_gap=1.0)
    await sender.send(1, "a")
    await sender.send(1, "b")
    await sender.send(2, "c")
    assert len(sleeps) == 1 and 0 < sleeps[0] <= 1.0


def test_render_cards_one_link_per_source(app_config):
    from jobbot.delivery.batch import render_cards
    from jobbot.pipeline.filters import MatchResult

    v = vac(id=7)
    links = {7: [VacancyLink(vacancy_id=7, source="weworkremotely", url="https://w/1"),
                 VacancyLink(vacancy_id=7, source="weworkremotely", url="https://w/2"),
                 VacancyLink(vacancy_id=7, source="habr_career", url="https://h/1")]}
    [(_, card)] = render_cards([(v, MatchResult(True))], links, app_config, TZ, "USD")
    assert card.count("We Work Remotely") == 1 and "https://w/2" not in card
    assert '<a href="https://h/1">Хабр Карьера</a>' in card
