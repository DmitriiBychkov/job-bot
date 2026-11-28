"""/profiles: список профилей — вкл/выкл, изменить, дублировать, удалить (с подтверждением).

Callback-данные: pf:<действие>:<id профиля>.
"""

from __future__ import annotations

from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobbot.bot.wizard import start_wizard
from jobbot.config import AppConfig
from jobbot.db.config_import import get_or_create_user
from jobbot.db.models import Delivery, Profile, User
from jobbot.profiles import draft_from_profile, frequency_text

router = Router(name="profiles")


async def _user_profiles(session: AsyncSession, user: User) -> list[Profile]:
    return list((await session.execute(
        select(Profile).where(Profile.user_id == user.id).order_by(Profile.id)
    )).scalars())


def render_list(profiles: list[Profile]) -> tuple[str, InlineKeyboardMarkup | None]:
    if not profiles:
        return "Профилей пока нет. Создать — /new", None
    lines = ["<b>Профили поиска</b>", ""]
    kb = InlineKeyboardBuilder()
    for p in profiles:
        status = "🟢" if p.enabled else "⏸"
        source = " · из config.yaml" if p.managed_by_config else ""
        lines.append(f"{status} <b>{escape(p.name)}</b> — {frequency_text(draft_from_profile(p))}"
                     f"{source}")
        kb.button(text=f"{status} {p.name[:24]}", callback_data=f"pf:toggle:{p.id}")
        kb.button(text="✏️", callback_data=f"pf:edit:{p.id}")
        kb.button(text="📄", callback_data=f"pf:dup:{p.id}")
        kb.button(text="🗑", callback_data=f"pf:del:{p.id}")
    kb.adjust(4)
    lines += ["", "Нажмите на название, чтобы включить или выключить. "
                  "✏️ — изменить, 📄 — дублировать, 🗑 — удалить."]
    return "\n".join(lines), kb.as_markup()


@router.message(Command("profiles"))
async def cmd_profiles(message: Message, sessionmaker: async_sessionmaker,
                       app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await get_or_create_user(session, message.from_user.id,
                                        app_config.defaults.timezone)
        profiles = await _user_profiles(session, user)
        await session.commit()
    text, markup = render_list(profiles)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("pf:"))
async def on_profiles_callback(
    query: CallbackQuery, state: FSMContext, sessionmaker: async_sessionmaker,
    app_config: AppConfig, runtime=None,
) -> None:
    _, action, raw_id = query.data.split(":", 2)
    async with sessionmaker() as session:
        user = await get_or_create_user(session, query.from_user.id,
                                        app_config.defaults.timezone)
        profile = await session.get(Profile, int(raw_id)) if raw_id.isdigit() else None
        if action != "list" and (profile is None or profile.user_id != user.id):
            await query.answer("Профиль не найден", show_alert=True)
            return

        changed = False
        if action == "toggle":
            profile.enabled = not profile.enabled
            changed = True
        elif action == "dup":
            copy = Profile(user_id=user.id)
            names = {p.name for p in await _user_profiles(session, user)}
            name, n = f"{profile.name} (копия)", 2
            while name in names:
                name, n = f"{profile.name} (копия {n})", n + 1
            for attr in ("filters", "interval_min", "schedule_times", "delivery_mode",
                         "quiet_from", "quiet_to", "quiet_mode", "strict_unknown"):
                setattr(copy, attr, getattr(profile, attr))
            copy.name, copy.enabled, copy.managed_by_config = name, False, False
            session.add(copy)
            changed = True
        elif action == "del":
            kb = InlineKeyboardBuilder()
            kb.button(text="🗑 Да, удалить", callback_data=f"pf:delok:{profile.id}")
            kb.button(text="Отмена", callback_data="pf:list:0")
            await query.message.edit_text(
                f"Удалить профиль <b>{escape(profile.name)}</b>? Это нельзя отменить.",
                reply_markup=kb.as_markup())
            await query.answer()
            return
        elif action == "delok":
            # SQLite не каскадирует внешние ключи без PRAGMA — удаляем доставки явно
            await session.execute(delete(Delivery).where(Delivery.profile_id == profile.id))
            await session.delete(profile)
            changed = True
        elif action == "edit":
            draft = draft_from_profile(profile)
            pid = profile.id
            await session.commit()
            await query.answer()
            await start_wizard(query.message, state, app_config, draft=draft, profile_id=pid)
            return

        await session.commit()
        profiles = await _user_profiles(session, user)

    if changed and runtime is not None:
        await runtime.reschedule()
    text, markup = render_list(profiles)
    await query.message.edit_text(text, reply_markup=markup)
    note = {"toggle": "Готово", "dup": "Копия создана выключенной", "delok": "Профиль удалён"}
    await query.answer(note.get(action))
