"""Реализация TelegramGateway на Telethon. Сессия — в data/telegram.session (раздел 8)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from telethon import TelegramClient, events, utils
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    FloodWaitError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.types import (
    Channel,
    MessageEntityBold,
    MessageEntityTextUrl,
    MessageEntityUrl,
)

from jobbot.config import DATA_DIR
from jobbot.telegram.parse import Post
from jobbot.telegram.reader import ChannelInfo, ChannelNotFound, FloodWait

log = logging.getLogger(__name__)

SESSION_PATH = DATA_DIR / "telegram"  # Telethon допишет .session
FLOOD_SLEEP_THRESHOLD = 60  # короткие FloodWait Telethon пережидает сам


def create_client(api_id: int, api_hash: str, session_path: Path = SESSION_PATH) -> TelegramClient:
    session_path.parent.mkdir(parents=True, exist_ok=True)
    return TelegramClient(str(session_path), api_id, api_hash,
                          flood_sleep_threshold=FLOOD_SLEEP_THRESHOLD)


def _button_url(button) -> str | None:
    """URL кнопки под постом. Схема кнопок меняется между слоями API — без привязки к классу."""
    for obj in (button, getattr(button, "type", None)):
        url = getattr(obj, "url", None)
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return url
    return None


def message_to_post(message, channel: str) -> Post:
    bold, urls = [], []
    for entity, text in message.get_entities_text() if message.entities else []:
        if isinstance(entity, MessageEntityBold):
            bold.append(text)
        elif isinstance(entity, MessageEntityTextUrl):
            urls.append(entity.url)
        elif isinstance(entity, MessageEntityUrl):
            urls.append(text if "://" in text else "https://" + text)
    markup = getattr(message, "reply_markup", None)
    for row in getattr(markup, "rows", None) or []:
        for button in getattr(row, "buttons", None) or []:
            url = _button_url(button)
            if url:
                urls.append(url)
    return Post(channel=channel, message_id=message.id, date=message.date,
                text=message.message or "", bold=bold, urls=urls)


class TelethonGateway:
    def __init__(self, client: TelegramClient) -> None:
        self.client = client
        self._entities: dict[str, Channel] = {}

    async def connect(self) -> bool:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            return False
        await self.client.get_me()  # после первого запроса Telethon начинает получать события
        return True

    async def _entity(self, username: str) -> Channel:
        if username in self._entities:
            return self._entities[username]
        try:
            entity = await self.client.get_entity(username)
        except (UsernameNotOccupiedError, UsernameInvalidError, ChannelInvalidError,
                ChannelPrivateError, ValueError) as exc:
            raise ChannelNotFound("канал не найден или закрыт") from exc
        except FloodWaitError as exc:
            raise FloodWait(exc.seconds) from exc
        if not isinstance(entity, Channel):
            raise ChannelNotFound("это не канал, а пользователь или бот")
        self._entities[username] = entity
        return entity

    async def resolve(self, username: str) -> ChannelInfo:
        entity = await self._entity(username)
        return ChannelInfo(peer_id=utils.get_peer_id(entity), title=entity.title,
                           joined=not getattr(entity, "left", True))

    async def join(self, username: str) -> None:
        entity = await self._entity(username)
        try:
            await self.client(JoinChannelRequest(entity))
        except FloodWaitError as exc:
            raise FloodWait(exc.seconds) from exc
        self._entities.pop(username, None)  # флаг left обновится при следующем resolve

    async def history(self, username: str, min_id: int, since: datetime, limit: int) -> list[Post]:
        entity = await self._entity(username)
        posts = []
        async for message in self.client.iter_messages(entity, min_id=min_id, limit=limit):
            if message.date and message.date < since:
                break
            if message.message:
                posts.append(message_to_post(message, username))
        return posts

    def on_new_post(self, callback: Callable[[int, Post], Awaitable[None]]) -> None:
        async def handler(event) -> None:
            if event.message and event.message.message:
                await callback(event.chat_id, message_to_post(event.message, ""))

        self.client.add_event_handler(handler, events.NewMessage(func=lambda e: e.is_channel))

    async def disconnect(self) -> None:
        await self.client.disconnect()
