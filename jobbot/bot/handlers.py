"""Базовые команды: /start (с выбором часового пояса), /help, /status."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BotCommand, CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from jobbot.bot.status import build_status_text
from jobbot.bot.wizard import start_wizard
from jobbot.config import AppConfig
from jobbot.db.config_import import get_or_create_user
from jobbot.db.models import Profile, User
from jobbot.scheduler import next_run_utc

router = Router(name="core")

BOT_COMMANDS = [
    BotCommand(command="start", description="Начать"),
    BotCommand(command="new", description="Новый профиль поиска"),
    BotCommand(command="profiles", description="Профили поиска"),
    BotCommand(command="now", description="Искать сейчас"),
    BotCommand(command="pause", description="Пауза рассылок"),
    BotCommand(command="resume", description="Возобновить рассылки"),
    BotCommand(command="channels", description="Telegram-каналы"),
    BotCommand(command="sources", description="Источники"),
    BotCommand(command="favorites", description="Избранное"),
    BotCommand(command="hidden", description="Скрытые компании"),
    BotCommand(command="history", description="История"),
    BotCommand(command="export", description="Экспорт CSV/XLSX"),
    BotCommand(command="export_config", description="Настройки в YAML"),
    BotCommand(command="settings", description="Настройки"),
    BotCommand(command="status", description="Статус бота и источников"),
    BotCommand(command="help", description="Справка"),
]

HELP_TEXT = (
    "<b>Бот поиска вакансий</b>\n"
    "Присылает новые вакансии по вашим профилям поиска.\n\n"
    "/new — создать профиль поиска (мастер с пробным поиском)\n"
    "/profiles — профили: включить/выключить, изменить, дублировать, удалить\n"
    "/now — внеплановый поиск по выбранному профилю\n"
    "/pause — пауза всех рассылок (например, в отпуске)\n"
    "/resume — возобновить рассылки\n"
    "/channels — Telegram-каналы: добавить @имя или ссылку, удалить\n"
    "/sources — источники: включить/выключить, последний опрос, ошибки\n"
    "/favorites — вакансии, отмеченные «Интересно»\n"
    "/hidden — скрытые компании: вернуть из списка\n"
    "/history — история присланных вакансий с поиском (включается в /settings)\n"
    "/export — выгрузка в CSV или XLSX (включается в /settings)\n"
    "/export_config — профили и каналы в формате config.yaml\n"
    "/settings — часовой пояс, история, экспорт, срок хранения истории\n"
    "/status — аптайм, следующий опрос, вакансии за 24 ч по источникам\n"
    "/help — эта справка\n"
    "/start — начать, выбор часового пояса\n\n"
    "Профиль можно задать и в config.yaml (раздел profiles); изменения в чате важнее файла."
)

TIMEZONES = {
    "Asia/Tbilisi": "Тбилиси (UTC+4)",
    "Europe/Moscow": "Москва (UTC+3)",
    "Asia/Yerevan": "Ереван (UTC+4)",
    "UTC": "UTC",
}


class TzInput(StatesGroup):
    waiting = State()


def tz_keyboard():
    kb = InlineKeyboardBuilder()
    for tz, label in TIMEZONES.items():
        kb.button(text=label, callback_data=f"tz:{tz}")
    kb.button(text="Другой — ввести вручную", callback_data="tz:manual")
    kb.adjust(2, 2, 1)
    return kb.as_markup()


async def _after_timezone(message: Message, state: FSMContext, sessionmaker: async_sessionmaker,
                          user_id: int, app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        profiles = await session.scalar(
            select(func.count()).select_from(Profile).where(Profile.user_id == user_id))
    if profiles:
        await message.answer(f"Профилей поиска: {profiles}. Управление — /profiles, справка — /help")
    else:
        await start_wizard(message, state, app_config)


async def _set_timezone(sessionmaker: async_sessionmaker, telegram_id: int, tz: str,
                        default_tz: str) -> User:
    async with sessionmaker() as session:
        user = await get_or_create_user(session, telegram_id, default_tz)
        user.timezone = tz
        user.timezone_confirmed = True
        await session.commit()
        return user


@router.message(CommandStart())
async def cmd_start(
    message: Message, state: FSMContext, sessionmaker: async_sessionmaker,
    app_config: AppConfig,
) -> None:
    await state.clear()
    async with sessionmaker() as session:
        user = await get_or_create_user(
            session, message.from_user.id, app_config.defaults.timezone
        )
        await session.commit()
    if not user.timezone_confirmed:
        await message.answer(
            "Привет! Я присылаю новые вакансии по вашим профилям поиска.\n\n"
            "Сначала выберите часовой пояс — в нём показываются даты и работает расписание.",
            reply_markup=tz_keyboard(),
        )
        return
    await message.answer("Привет! Я присылаю новые вакансии по вашим профилям поиска.")
    await _after_timezone(message, state, sessionmaker, user.id, app_config)


@router.callback_query(F.data.startswith("tz:"))
async def on_timezone(query: CallbackQuery, state: FSMContext, sessionmaker: async_sessionmaker,
                      app_config: AppConfig, runtime=None) -> None:
    tz = query.data.split(":", 1)[1]
    if tz == "manual":
        await state.set_state(TzInput.waiting)
        await query.message.edit_text(
            "Напишите часовой пояс в формате IANA, например <code>Europe/Berlin</code> "
            "или <code>Asia/Almaty</code>.")
        await query.answer()
        return
    if tz not in TIMEZONES:
        await query.answer()
        return
    user = await _set_timezone(sessionmaker, query.from_user.id, tz, app_config.defaults.timezone)
    if runtime is not None:
        await runtime.reschedule()  # «в заданное время» и тихий режим — в новом поясе
    await query.message.edit_text(f"Часовой пояс: <b>{TIMEZONES[tz]}</b>.")
    await query.answer()
    await _after_timezone(query.message, state, sessionmaker, user.id, app_config)


@router.message(TzInput.waiting, F.text & ~F.text.startswith("/"))
async def on_timezone_text(message: Message, state: FSMContext,
                           sessionmaker: async_sessionmaker, app_config: AppConfig,
                           runtime=None) -> None:
    tz = message.text.strip()
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        await message.answer("Не знаю такого часового пояса. Пример: <code>Europe/Berlin</code>")
        return
    await state.clear()
    user = await _set_timezone(sessionmaker, message.from_user.id, tz, app_config.defaults.timezone)
    if runtime is not None:
        await runtime.reschedule()
    await message.answer(f"Часовой пояс: <b>{tz}</b>.")
    await _after_timezone(message, state, sessionmaker, user.id, app_config)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("status"))
async def cmd_status(
    message: Message,
    sessionmaker: async_sessionmaker,
    app_config: AppConfig,
    started_at: datetime,
    scheduler: AsyncIOScheduler,
    skipped_sources: dict | None = None,
    telegram_reader=None,
) -> None:
    async with sessionmaker() as session:
        user = await get_or_create_user(
            session, message.from_user.id, app_config.defaults.timezone
        )
        await session.commit()
        text = await build_status_text(
            session,
            app_config,
            started_at=started_at,
            next_poll_at=next_run_utc(scheduler),
            tz_name=user.timezone,
            skipped=skipped_sources,
            telegram_summary=telegram_reader.summary() if telegram_reader else None,
        )
    await message.answer(text)
