"""Отправка в Telegram с учётом лимитов: не чаще 1 сообщения в секунду в чат, 429 → retry_after."""

from __future__ import annotations

import asyncio
import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import LinkPreviewOptions, Message

log = logging.getLogger(__name__)


class Sender:
    def __init__(self, bot: Bot, min_gap: float = 1.0, max_retries: int = 3) -> None:
        self.bot = bot
        self.min_gap = min_gap
        self.max_retries = max_retries
        self._last: dict[int, float] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    async def send(self, chat_id: int, text: str, disable_notification: bool = False,
                   reply_markup=None, preview_url: str | None = None) -> Message:
        """preview_url — показать превью этой ссылки (поштучная карточка); иначе без превью."""
        lock = self._locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            for attempt in range(self.max_retries + 1):
                wait = self._last.get(chat_id, 0.0) + self.min_gap - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                try:
                    message = await self.bot.send_message(
                        chat_id,
                        text,
                        link_preview_options=(
                            LinkPreviewOptions(url=preview_url) if preview_url
                            else LinkPreviewOptions(is_disabled=True)),
                        disable_notification=disable_notification,
                        reply_markup=reply_markup,
                    )
                    self._last[chat_id] = time.monotonic()
                    return message
                except TelegramRetryAfter as exc:
                    if attempt >= self.max_retries:
                        raise
                    log.warning("Telegram 429, жду %s с", exc.retry_after)
                    await asyncio.sleep(exc.retry_after)
        raise RuntimeError("unreachable")
