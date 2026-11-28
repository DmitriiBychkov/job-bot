from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.types import CallbackQuery, Chat, Message, User as TgUser
from sqlalchemy import select

from jobbot.bot import handlers
from jobbot.bot.access import PRIVATE_TEXT, AccessMiddleware
from jobbot.bot.status import build_status_text, format_uptime
from jobbot.db.models import SourceState, User, Vacancy, VacancyLink
from jobbot.scheduler import create_scheduler, next_run_utc

NOW = datetime(2026, 11, 27, 12, 0)


def make_message(user_id: int, text: str = "/start") -> Message:
    return Message(
        message_id=1,
        date=NOW,
        chat=Chat(id=user_id, type="private"),
        from_user=TgUser(id=user_id, is_bot=False, first_name="T"),
        text=text,
    )


# --- TC-12: доступ ---------------------------------------------------------

async def test_tc12_stranger_gets_private_message():
    mw = AccessMiddleware([111])
    handler = AsyncMock()
    with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
        await mw(handler, make_message(999), {})
    handler.assert_not_called()
    answer.assert_awaited_once_with(PRIVATE_TEXT)


async def test_tc12_stranger_callback_blocked():
    mw = AccessMiddleware([111])
    handler = AsyncMock()
    cb = CallbackQuery(
        id="1", from_user=TgUser(id=999, is_bot=False, first_name="T"),
        chat_instance="x", data="fav:1",
    )
    with patch.object(CallbackQuery, "answer", new_callable=AsyncMock) as answer:
        await mw(handler, cb, {})
    handler.assert_not_called()
    answer.assert_awaited_once()


async def test_allowed_user_passes():
    mw = AccessMiddleware([111])
    handler = AsyncMock(return_value="ok")
    assert await mw(handler, make_message(111), {}) == "ok"
    handler.assert_awaited_once()


# --- /start, /help ---------------------------------------------------------

async def test_help_lists_commands():
    with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
        await handlers.cmd_help(make_message(111, "/help"))
    text = answer.await_args.args[0]
    for cmd in ("/start", "/new", "/profiles", "/status", "/help"):
        assert cmd in text


# --- /status ---------------------------------------------------------------

def test_format_uptime():
    assert format_uptime(timedelta(minutes=5)) == "5 мин"
    assert format_uptime(timedelta(hours=2, minutes=3)) == "2 ч 3 мин"
    assert format_uptime(timedelta(days=1, minutes=1)) == "1 д 0 ч 1 мин"


async def test_status_counts_last_24h(sessionmaker, app_config):
    async with sessionmaker() as s:
        fresh = Vacancy(fingerprint="a", title="QA", first_seen_at=NOW - timedelta(hours=1))
        old = Vacancy(fingerprint="b", title="Dev", first_seen_at=NOW - timedelta(hours=30))
        s.add_all([fresh, old])
        await s.flush()
        s.add_all([
            VacancyLink(vacancy_id=fresh.id, source="remoteok", url="u1", external_id="1"),
            VacancyLink(vacancy_id=old.id, source="remoteok", url="u2", external_id="2"),
            VacancyLink(vacancy_id=fresh.id, source="telegram", url="u3", external_id="3"),
        ])
        s.add(SourceState(source="remoteok", last_success_at=NOW - timedelta(minutes=10)))
        await s.commit()

        text = await build_status_text(
            s, app_config, started_at=NOW - timedelta(hours=2), next_poll_at=None,
            tz_name="Asia/Tbilisi", now=NOW,
        )
    assert "Аптайм: 2 ч 0 мин" in text
    assert "не запланирован" in text
    assert "Remote OK: 1 (последний опрос 27.11.2026 15:50)" in text  # UTC+4
    assert "Telegram-каналы: 1" in text
    assert "Remotive: 0 (ещё не опрашивался)" in text


async def test_status_handler(sessionmaker, app_config):
    scheduler = MagicMock()
    scheduler.get_jobs.return_value = []
    with patch.object(Message, "answer", new_callable=AsyncMock) as answer:
        await handlers.cmd_status(
            make_message(111, "/status"), sessionmaker, app_config, NOW, scheduler
        )
    assert "<b>Статус</b>" in answer.await_args.args[0]


def test_next_run_utc_empty_scheduler():
    assert next_run_utc(create_scheduler()) is None
