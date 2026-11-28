"""/channels — список Telegram-каналов: добавить @имя или ссылку, удалить (раздел 6).

Список хранится в config.yaml (блок channels переписывается, остальной файл — нет).
"""

from __future__ import annotations

import logging
import re
from html import escape
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from jobbot.config import AppConfig
from jobbot.telegram.channels import ChannelRefError, parse_channel_ref, save_channels

log = logging.getLogger(__name__)
router = Router(name="channels")

_ICONS = {"ok": "✅", "error": "⚠️", "pending": "⏳"}


class ChannelInput(StatesGroup):
    waiting = State()


def render_channels(app_config: AppConfig, reader=None) -> tuple[str, InlineKeyboardMarkup]:
    lines = ["<b>Telegram-каналы</b>"]
    if reader is None:
        lines.append("Чтение каналов не настроено: нужны TG_API_ID и TG_API_HASH в .env "
                     "и вход через <code>python -m jobbot.tg_login</code>.")
    elif not reader.connected:
        lines.append(f"Telegram не подключён: {escape(reader.summary())}")
    lines.append("")
    kb = InlineKeyboardBuilder()
    if not app_config.channels:
        lines.append("Список пуст.")
    for name in app_config.channels:
        status = reader.status.get(name) if reader else None
        icon = _ICONS.get(status.state if status else "pending", "⏳")
        line = f"{icon} @{escape(name)}"
        if status and status.title:
            line += f" — {escape(status.title)}"
        if status and status.error:
            line += f"\n    <i>{escape(status.error)}</i>"
        lines.append(line)
        kb.button(text=f"✖ @{name}", callback_data=f"ch:del:{name}")
    kb.button(text="➕ Добавить", callback_data="ch:add")
    kb.adjust(2)
    return "\n".join(lines), kb.as_markup()


@router.message(Command("channels"))
async def cmd_channels(message: Message, state: FSMContext, app_config: AppConfig,
                       telegram_reader=None) -> None:
    await state.clear()
    text, markup = render_channels(app_config, telegram_reader)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "ch:add")
async def on_add(query: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(ChannelInput.waiting)
    await query.answer()
    await query.message.answer(
        "Пришлите @имя канала или ссылку t.me/имя (можно несколько через пробел).\n"
        "Нужен публичный канал. /channels — отмена.")


@router.message(ChannelInput.waiting, F.text, ~F.text.startswith("/"))
async def on_channel_text(message: Message, state: FSMContext, app_config: AppConfig,
                          config_path: Path, telegram_reader=None) -> None:
    replies, added = [], []
    for ref in [r for r in re.split(r"[\s,]+", message.text) if r]:
        try:
            name = parse_channel_ref(ref)
        except ChannelRefError as exc:
            replies.append(f"⚠️ {escape(ref)}: {escape(str(exc))}")
            continue
        if name in app_config.channels or name in added:
            replies.append(f"@{escape(name)} уже в списке")
            continue
        added.append(name)
    if not added and not replies:
        await message.answer("Не нашёл имени канала. Пришлите @имя или ссылку t.me/имя.")
        return
    await state.clear()
    if added:
        app_config.channels.extend(added)
        save_channels(config_path, app_config.channels)
        log.info("Каналы добавлены: %s", ", ".join(added))
        if telegram_reader is not None and telegram_reader.connected:
            await message.answer("Подключаю: " + ", ".join(f"@{escape(n)}" for n in added) + "…")
        for name in added:
            if telegram_reader is None:
                replies.append(f"@{escape(name)} добавлен в config.yaml")
                continue
            status = await telegram_reader.add_channel(name)
            if status.state == "ok":
                replies.append(f"✅ @{escape(name)} подключён")
            else:
                replies.append(f"⚠️ @{escape(name)} добавлен в список, но не читается: "
                               f"{escape(status.error or 'неизвестная ошибка')}")
    await message.answer("\n".join(replies))
    text, markup = render_channels(app_config, telegram_reader)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("ch:del:"))
async def on_delete(query: CallbackQuery, app_config: AppConfig, config_path: Path,
                    telegram_reader=None) -> None:
    name = query.data.removeprefix("ch:del:")
    if name in app_config.channels:
        app_config.channels.remove(name)
        save_channels(config_path, app_config.channels)
        log.info("Канал удалён из списка: %s", name)
        if telegram_reader is not None:
            await telegram_reader.remove_channel(name)
        await query.answer(f"@{name} удалён")
    else:
        await query.answer("Этого канала уже нет в списке")
    text, markup = render_channels(app_config, telegram_reader)
    await query.message.edit_text(text, reply_markup=markup)
