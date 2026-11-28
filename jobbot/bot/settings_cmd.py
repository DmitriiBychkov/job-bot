"""/settings, /pause, /resume, /now, /sources (раздел 6)."""

from __future__ import annotations

import logging
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from jobbot.bot.handlers import TIMEZONES
from jobbot.config import AppConfig
from jobbot.config_edit import save_source_enabled
from jobbot.db.config_import import get_or_create_user
from jobbot.db.models import Profile, SourceState, User
from jobbot.delivery.batch import FIRST_RUN_LIMIT

log = logging.getLogger(__name__)
router = Router(name="settings")

RETENTION_OPTIONS = (30, 90, 180, 365)
PAUSE_NOTE = "за время паузы"
TELEGRAM = "telegram"


class SettingsTz(StatesGroup):
    waiting = State()


def _onoff(flag: bool) -> str:
    return "вкл" if flag else "выкл"


# --- /settings ------------------------------------------------------------------------

def render_settings(user: User) -> tuple[str, InlineKeyboardMarkup]:
    tz_label = TIMEZONES.get(user.timezone, user.timezone)
    text = (
        "⚙️ <b>Настройки</b>\n"
        f"Часовой пояс: <b>{escape(tz_label)}</b>\n"
        f"История (/history): <b>{_onoff(user.history_enabled)}</b>\n"
        f"Экспорт (/export): <b>{_onoff(user.export_enabled)}</b>\n"
        f"Хранить историю: <b>{user.history_retention_days} дней</b>\n\n"
        "<i>Избранное хранится, пока вы его не уберёте.</i>"
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="🕐 Часовой пояс", callback_data="st:tz")
    kb.button(text=f"История: {_onoff(user.history_enabled)}", callback_data="st:history")
    kb.button(text=f"Экспорт: {_onoff(user.export_enabled)}", callback_data="st:export")
    for days in RETENTION_OPTIONS:
        mark = "✅ " if user.history_retention_days == days else ""
        kb.button(text=f"{mark}{days} дн.", callback_data=f"st:keep:{days}")
    kb.adjust(1, 2, len(RETENTION_OPTIONS))
    return text, kb.as_markup()


def tz_settings_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for tz, label in TIMEZONES.items():
        kb.button(text=label, callback_data=f"st:tzset:{tz}")
    kb.button(text="Другой — ввести вручную", callback_data="st:tzset:manual")
    kb.button(text="← Назад", callback_data="st:back")
    kb.adjust(2, 2, 1, 1)
    return kb.as_markup()


@router.message(Command("settings"))
async def cmd_settings(message: Message, state: FSMContext, sessionmaker: async_sessionmaker,
                       app_config: AppConfig) -> None:
    await state.clear()
    async with sessionmaker() as session:
        user = await get_or_create_user(session, message.from_user.id, app_config.defaults.timezone)
        await session.commit()
    text, markup = render_settings(user)
    await message.answer(text, reply_markup=markup)


async def _apply_timezone(sessionmaker, telegram_id: int, tz: str, app_config: AppConfig,
                          runtime) -> User:
    async with sessionmaker() as session:
        user = await get_or_create_user(session, telegram_id, app_config.defaults.timezone)
        user.timezone, user.timezone_confirmed = tz, True
        await session.commit()
    if runtime is not None:
        await runtime.reschedule()  # расписание «в заданное время» и тихий режим — в новом поясе
    return user


@router.callback_query(F.data.startswith("st:"))
async def on_settings(query: CallbackQuery, state: FSMContext, sessionmaker: async_sessionmaker,
                      app_config: AppConfig, runtime=None) -> None:
    parts = query.data.split(":")
    action = parts[1]
    if action == "tz":
        await query.answer()
        await query.message.edit_text("Выберите часовой пояс:", reply_markup=tz_settings_keyboard())
        return
    if action == "tzset" and parts[2] == "manual":
        await state.set_state(SettingsTz.waiting)
        await query.answer()
        await query.message.edit_text(
            "Напишите часовой пояс в формате IANA, например <code>Europe/Berlin</code>.")
        return
    async with sessionmaker() as session:
        user = await get_or_create_user(session, query.from_user.id, app_config.defaults.timezone)
        if action == "history":
            user.history_enabled = not user.history_enabled
        elif action == "export":
            user.export_enabled = not user.export_enabled
        elif action == "keep" and parts[2].isdigit() and int(parts[2]) in RETENTION_OPTIONS:
            user.history_retention_days = int(parts[2])
        await session.commit()
    if action == "tzset" and parts[2] in TIMEZONES:
        user = await _apply_timezone(sessionmaker, query.from_user.id, parts[2], app_config, runtime)
    await query.answer()
    text, markup = render_settings(user)
    await query.message.edit_text(text, reply_markup=markup)


@router.message(SettingsTz.waiting, F.text & ~F.text.startswith("/"))
async def on_settings_tz_text(message: Message, state: FSMContext, sessionmaker: async_sessionmaker,
                              app_config: AppConfig, runtime=None) -> None:
    tz = message.text.strip()
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        await message.answer("Не знаю такого часового пояса. Пример: <code>Europe/Berlin</code>")
        return
    await state.clear()
    user = await _apply_timezone(sessionmaker, message.from_user.id, tz, app_config, runtime)
    text, markup = render_settings(user)
    await message.answer(text, reply_markup=markup)


# --- /pause, /resume --------------------------------------------------------------------

@router.message(Command("pause"))
async def cmd_pause(message: Message, sessionmaker: async_sessionmaker,
                    app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await get_or_create_user(session, message.from_user.id, app_config.defaults.timezone)
        already = user.paused
        user.paused = True
        await session.commit()
    await message.answer("⏸ Рассылки уже на паузе. /resume — возобновить." if already else
                         "⏸ Все рассылки на паузе. Сбор вакансий продолжается.\n/resume — возобновить.")


@router.message(Command("resume"))
async def cmd_resume(message: Message, sessionmaker: async_sessionmaker,
                     app_config: AppConfig, runtime=None) -> None:
    async with sessionmaker() as session:
        user = await get_or_create_user(session, message.from_user.id, app_config.defaults.timezone)
        was_paused = user.paused
        user.paused = False
        await session.commit()
        profiles = list((await session.execute(
            select(Profile).where(Profile.user_id == user.id, Profile.enabled.is_(True)))).scalars())
    if not was_paused:
        await message.answer("▶️ Рассылки и так идут.")
        return
    await message.answer(f"▶️ Рассылки возобновлены. Накопленное за паузу — не больше "
                         f"{FIRST_RUN_LIMIT} последних вакансий на профиль.")
    if runtime is not None:
        for p in profiles:
            await runtime.deliver(p.id, force_batch=True, note=PAUSE_NOTE, cap=FIRST_RUN_LIMIT)


# --- /now ---------------------------------------------------------------------------------

@router.message(Command("now"))
async def cmd_now(message: Message, sessionmaker: async_sessionmaker, app_config: AppConfig,
                  runtime=None) -> None:
    async with sessionmaker() as session:
        user = await get_or_create_user(session, message.from_user.id, app_config.defaults.timezone)
        await session.commit()
        profiles = list((await session.execute(
            select(Profile).where(Profile.user_id == user.id).order_by(Profile.id))).scalars())
    if not profiles:
        await message.answer("Профилей пока нет. Создать — /new")
        return
    if len(profiles) == 1:
        await _run_now(message, profiles[0], user, sessionmaker, runtime)
        return
    kb = InlineKeyboardBuilder()
    for p in profiles:
        kb.button(text=("" if p.enabled else "⏸ ") + p.name[:40], callback_data=f"now:{p.id}")
    kb.adjust(1)
    await message.answer("По какому профилю искать?", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("now:"))
async def on_now(query: CallbackQuery, sessionmaker: async_sessionmaker, app_config: AppConfig,
                 runtime=None) -> None:
    pid = query.data.removeprefix("now:")
    async with sessionmaker() as session:
        user = await get_or_create_user(session, query.from_user.id, app_config.defaults.timezone)
        profile = await session.get(Profile, int(pid)) if pid.isdigit() else None
        await session.commit()
    await query.answer()
    if profile is None or profile.user_id != user.id:
        await query.message.answer("Профиль не найден")
        return
    await _run_now(query.message, profile, user, sessionmaker, runtime)


async def _run_now(message: Message, profile: Profile, user: User, sessionmaker, runtime) -> None:
    if user.paused:
        await message.answer("Рассылки на паузе — сначала /resume.")
        return
    if not profile.enabled:
        await message.answer(f"Профиль «{escape(profile.name)}» выключен — включите его в /profiles.")
        return
    if runtime is None:
        await message.answer("Планировщик не запущен.")
        return
    await message.answer(f"🔎 Ищу по профилю «{escape(profile.name)}»…")
    await runtime.collect_due()
    result = await runtime.deliver(profile.id, force_batch=True, ignore_quiet=True)
    if result is None:
        await message.answer("Не получилось — подробности в logs/bot.log.")
    elif result.sent == 0:
        await message.answer(f"Новых вакансий по профилю «{escape(profile.name)}» нет. "
                             "Уже присланные повторно не приходят.")


# --- /sources -------------------------------------------------------------------------------

def _fmt(dt, tz: str) -> str:
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(tz)).strftime("%d.%m %H:%M")


def render_sources(app_config: AppConfig, states: dict[str, SourceState], skipped: dict[str, str],
                   tz: str) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["<b>Источники</b> — нажмите, чтобы включить или выключить", ""]
    kb = InlineKeyboardBuilder()
    for name, src in app_config.sources.items():
        title = src.title or name
        icon = "✅" if src.enabled else "⬜"
        line = f"{icon} <b>{escape(title)}</b>"
        state = states.get(name)
        if src.enabled and name in skipped:
            line += f" — не опрашивается: {escape(skipped[name])}"
        elif state and state.consecutive_failures and state.last_error:
            line += f" — ошибка ({state.consecutive_failures} подряд): {escape(state.last_error[:80])}"
        elif state and state.last_success_at:
            line += f" — последний успешный опрос {_fmt(state.last_success_at, tz)}"
        elif src.enabled:
            line += " — ещё не опрашивался"
        lines.append(line)
        kb.button(text=f"{icon} {title}", callback_data=f"src:{name}")
    kb.adjust(2)
    return "\n".join(lines), kb.as_markup()


async def _states(sessionmaker) -> dict[str, SourceState]:
    async with sessionmaker() as session:
        return {s.source: s for s in (await session.execute(select(SourceState))).scalars()}


@router.message(Command("sources"))
async def cmd_sources(message: Message, sessionmaker: async_sessionmaker, app_config: AppConfig,
                      skipped_sources: dict | None = None) -> None:
    async with sessionmaker() as session:
        user = await get_or_create_user(session, message.from_user.id, app_config.defaults.timezone)
        await session.commit()
    text, markup = render_sources(app_config, await _states(sessionmaker), skipped_sources or {},
                                  user.timezone)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("src:"))
async def on_source(query: CallbackQuery, sessionmaker: async_sessionmaker, app_config: AppConfig,
                    config_path: Path, runtime=None, skipped_sources: dict | None = None) -> None:
    name = query.data.removeprefix("src:")
    src = app_config.sources.get(name)
    if src is None:
        await query.answer("Нет такого источника")
        return
    enabled = not src.enabled
    skipped = skipped_sources if skipped_sources is not None else {}
    save_source_enabled(config_path, name, enabled)
    log.info("Источник %s: %s из чата", name, "включён" if enabled else "выключен")
    src.enabled = enabled
    if name == TELEGRAM:  # Telethon подключается при старте
        await query.answer("Применится после перезапуска бота", show_alert=True)
    else:
        reason = await runtime.set_source_enabled(name, enabled) if runtime else None
        if enabled and reason:
            skipped[name] = reason
            await query.answer(f"Включён, но не опрашивается: {reason}", show_alert=True)
        else:
            skipped.pop(name, None)
            await query.answer("Включён" if enabled else "Выключен")
    async with sessionmaker() as session:
        user = await get_or_create_user(session, query.from_user.id, app_config.defaults.timezone)
        await session.commit()
    text, markup = render_sources(app_config, await _states(sessionmaker), skipped, user.timezone)
    await query.message.edit_text(text, reply_markup=markup)
