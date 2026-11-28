"""Доступ: бот отвечает только Telegram ID из ALLOWED_USER_IDS (раздел 6, TC-12)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

PRIVATE_TEXT = "Бот приватный"

log = logging.getLogger(__name__)


class AccessMiddleware(BaseMiddleware):
    def __init__(self, allowed_ids: list[int]) -> None:
        self.allowed_ids = set(allowed_ids)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is not None and user.id in self.allowed_ids:
            return await handler(event, data)

        log.info("Отказ в доступе: user_id=%s", user.id if user else None)
        if isinstance(event, Message):
            await event.answer(PRIVATE_TEXT)
        elif isinstance(event, CallbackQuery):
            await event.answer(PRIVATE_TEXT, show_alert=True)
        return None
