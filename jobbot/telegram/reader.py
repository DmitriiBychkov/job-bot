"""Чтение Telegram-каналов (раздел 3): события о новых постах + догон истории после простоя.

Telethon только читает: не пишет в каналы и подписывается на них по одному, с паузой
между подписками и ожиданием при FloodWait (раздел 8). Сам Telethon спрятан за
TelegramGateway — тесты подменяют его фейком.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from jobbot.config import AppConfig
from jobbot.db.models import Channel, Vacancy, utcnow
from jobbot.pipeline.collector import mark_failure, store_items
from jobbot.telegram.parse import SOURCE, Post, VacancyRules, parse_post

log = logging.getLogger(__name__)

HISTORY_LIMIT = 300  # постов на канал при догоне — с запасом на 72 ч у самых активных
MAX_FLOOD_WAIT = 3600


class ChannelNotFound(Exception):
    pass


class FloodWait(Exception):
    def __init__(self, seconds: int) -> None:
        super().__init__(f"FloodWait {seconds} с")
        self.seconds = seconds


@dataclass(slots=True)
class ChannelInfo:
    peer_id: int
    title: str | None
    joined: bool


class TelegramGateway(Protocol):
    async def connect(self) -> bool: ...  # True — вход выполнен
    async def resolve(self, username: str) -> ChannelInfo: ...
    async def join(self, username: str) -> None: ...
    async def history(self, username: str, min_id: int, since: datetime,
                      limit: int) -> list[Post]: ...
    def on_new_post(self, callback: Callable[[int, Post], Awaitable[None]]) -> None: ...
    async def disconnect(self) -> None: ...


@dataclass(slots=True)
class ChannelStatus:
    username: str
    title: str | None = None
    state: str = "pending"  # pending / ok / error
    error: str | None = None


class TelegramReader:
    def __init__(self, gateway: TelegramGateway, sessionmaker: async_sessionmaker,
                 app_config: AppConfig, sleep=asyncio.sleep) -> None:
        self.gateway = gateway
        self.sessionmaker = sessionmaker
        self.app_config = app_config
        self.rules = VacancyRules(app_config.telegram)
        self.status: dict[str, ChannelStatus] = {}
        self.by_peer: dict[int, str] = {}
        self.connected = False
        self.error: str | None = None
        self._sleep = sleep
        self.on_new: Callable[[], Awaitable[None]] | None = None  # поштучная доставка сразу
        self._lock = asyncio.Lock()  # подписки — строго по одной

    # --- запуск ------------------------------------------------------------------

    async def start(self) -> None:
        """Подключиться, подписаться на недостающие каналы, догнать пропущенное."""
        try:
            self.connected = await self.gateway.connect()
        except Exception as exc:
            await self._fail(f"не удалось подключиться к Telegram: {type(exc).__name__}: {exc}")
            return
        if not self.connected:
            await self._fail("не выполнен вход — запустите python -m jobbot.tg_login")
            return
        self.gateway.on_new_post(self.handle_post)
        await self._sync_db(self.app_config.channels)
        for name in list(self.app_config.channels):
            if await self.attach(name):
                await self.catch_up(name)
        ok = sum(1 for s in self.status.values() if s.state == "ok")
        log.info("Telegram: подключено каналов %d из %d", ok, len(self.app_config.channels))

    async def stop(self) -> None:
        if self.connected:
            await self.gateway.disconnect()
        self.connected = False

    async def _fail(self, error: str) -> None:
        self.error = error
        log.warning("Telegram: %s", error)
        await mark_failure(self.sessionmaker, SOURCE, error)

    async def _sync_db(self, names: list[str]) -> None:
        async with self.sessionmaker() as session:
            rows = {c.username: c for c in (await session.execute(select(Channel))).scalars()}
            for name in names:
                if name not in rows:
                    session.add(Channel(username=name, enabled=True))
                else:
                    rows[name].enabled = True
            for name, row in rows.items():
                if name not in names:
                    row.enabled = False
            await session.commit()

    # --- каналы --------------------------------------------------------------------

    async def attach(self, name: str) -> bool:
        """Найти канал и, если аккаунт не подписан, подписаться (по одному, с паузой)."""
        status = self.status.setdefault(name, ChannelStatus(name))
        try:
            info = await self.gateway.resolve(name)
            if not info.joined:
                async with self._lock:
                    await self._join(name)
                    await self._sleep(self.app_config.telegram.join_pause_sec)
        except ChannelNotFound as exc:
            status.state, status.error = "error", str(exc) or "канал не найден"
            log.warning("Telegram: @%s — %s", name, status.error)
            return False
        except Exception as exc:
            status.state, status.error = "error", f"{type(exc).__name__}: {exc}"
            log.warning("Telegram: @%s — %s", name, status.error)
            return False
        status.state, status.error, status.title = "ok", None, info.title
        self.by_peer[info.peer_id] = name
        async with self.sessionmaker() as session:
            row = await session.scalar(select(Channel).where(Channel.username == name))
            if row is not None and info.title:
                row.title = info.title
                await session.commit()
        return True

    async def _join(self, name: str) -> None:
        try:
            await self.gateway.join(name)
        except FloodWait as exc:
            wait = min(exc.seconds, MAX_FLOOD_WAIT)
            log.warning("Telegram: FloodWait %d с перед подпиской на @%s — ждём", exc.seconds, name)
            await self._sleep(wait)
            await self.gateway.join(name)
        log.info("Telegram: подписка на @%s", name)

    async def add_channel(self, name: str) -> ChannelStatus:
        """Для /channels: подключить новый канал сразу, без перезапуска."""
        await self._sync_db(self.app_config.channels)
        if not self.connected:
            return self.status.setdefault(
                name, ChannelStatus(name, state="error", error=self.error or "Telegram не подключён"))
        if await self.attach(name):
            await self.catch_up(name)
        return self.status[name]

    async def remove_channel(self, name: str) -> None:
        """Перестать читать канал. Подписку бот не трогает — только читает."""
        self.status.pop(name, None)
        for peer, username in list(self.by_peer.items()):
            if username == name:
                del self.by_peer[peer]
        await self._sync_db(self.app_config.channels)

    # --- посты --------------------------------------------------------------------

    async def catch_up(self, name: str) -> list[Vacancy]:
        """Посты после last_message_id, но не старше catchup_max_hours (раздел 8)."""
        async with self.sessionmaker() as session:
            row = await session.scalar(select(Channel).where(Channel.username == name))
            min_id = (row.last_message_id or 0) if row else 0
        since = (utcnow() - timedelta(hours=self.app_config.defaults.catchup_max_hours)
                 ).replace(tzinfo=UTC)
        try:
            posts = await self.gateway.history(name, min_id, since, HISTORY_LIMIT)
        except Exception as exc:
            status = self.status.setdefault(name, ChannelStatus(name))
            status.state, status.error = "error", f"догон не удался: {type(exc).__name__}: {exc}"
            log.warning("Telegram: @%s — %s", name, status.error)
            return []
        new = await self._process(name, posts)
        log.info("Telegram: @%s — догон %d постов, новых вакансий %d", name, len(posts), len(new))
        return new

    async def handle_post(self, peer_id: int, post: Post) -> None:
        name = self.by_peer.get(peer_id)
        if name is None:  # не наш канал (или удалён из списка)
            return
        post.channel = name
        try:
            new = await self._process(name, [post])
        except Exception:
            log.exception("Telegram: не удалось обработать пост @%s/%s", name, post.message_id)
            return
        if new:
            log.info("Telegram: @%s/%d — новая вакансия", name, post.message_id)
            if self.on_new is not None:
                await self.on_new()

    async def _process(self, name: str, posts: list[Post]) -> list[Vacancy]:
        raw = [r for r in (parse_post(p, self.rules) for p in posts) if r is not None]
        new = await store_items(self.sessionmaker, self.app_config, SOURCE, raw)
        if posts:
            top = max(p.message_id for p in posts)
            async with self.sessionmaker() as session:
                row = await session.scalar(select(Channel).where(Channel.username == name))
                if row is not None and (row.last_message_id or 0) < top:
                    row.last_message_id = top
                    await session.commit()
        return new

    def summary(self) -> str:
        if not self.connected:
            return self.error or "не подключён"
        total = len(self.app_config.channels)
        ok = sum(1 for n in self.app_config.channels
                 if self.status.get(n) and self.status[n].state == "ok")
        return f"подключено каналов {ok} из {total}"
