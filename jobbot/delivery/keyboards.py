"""Кнопки под вакансиями (раздел 6). callback_data — до 64 байт."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

FAV = "v:fav:"      # «Интересно» ⇄ «⭐ В избранном»
HIDE = "v:hide:"    # «Скрыть»
HIDE_CO = "v:hco:"  # «Скрыть компанию»
OPEN = "v:open:"    # номер вакансии в пачке → полная карточка с кнопками
UNDO_CO = "v:undo:"  # «Отменить» скрытие компании (30 с)
UNHIDE_CO = "hc:del:"  # /hidden — вернуть компанию


def card_keyboard(delivery_id: int, favorite: bool = False,
                  has_company: bool = True) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(text="⭐ В избранном" if favorite else "Интересно",
                             callback_data=f"{FAV}{delivery_id}"),
        InlineKeyboardButton(text="Скрыть", callback_data=f"{HIDE}{delivery_id}"),
    ]
    if has_company:
        row.append(InlineKeyboardButton(text="Скрыть компанию",
                                        callback_data=f"{HIDE_CO}{delivery_id}"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def batch_keyboard(numbered: list[tuple[int, int]]) -> InlineKeyboardMarkup | None:
    """numbered: (номер карточки, id доставки) — по 5 кнопок в ряд."""
    if not numbered:
        return None
    buttons = [InlineKeyboardButton(text=str(num), callback_data=f"{OPEN}{did}")
               for num, did in numbered]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[i:i + 5] for i in range(0, len(buttons), 5)])


def undo_keyboard(hidden_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Отменить", callback_data=f"{UNDO_CO}{hidden_id}")]])
