"""Точка входа: python -m jobbot.main"""

from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.utils.token import TokenValidationError

from jobbot.bot.access import AccessMiddleware
from jobbot.bot import cards_cmd, channels_cmd, history_cmd, profiles_cmd, settings_cmd, wizard
from jobbot.bot.handlers import BOT_COMMANDS, router
from jobbot.config import LOGS_DIR, AppConfig, Settings, get_settings, load_app_config
from jobbot.db.config_import import import_profiles
from jobbot.db.models import utcnow
from jobbot.db.session import create_engine, create_sessionmaker, run_migrations
from jobbot.delivery.sender import Sender
from jobbot.logging_setup import setup_logging
from jobbot.scheduler import Runtime, create_scheduler
from jobbot.sources.http import HttpFetcher, create_http_client
from jobbot.sources.registry import build_sources, make_source
from jobbot.sources.robots import RobotsChecker

log = logging.getLogger("jobbot")


def build_dispatcher(settings: Settings, app_config: AppConfig, sessionmaker, scheduler) -> Dispatcher:
    dp = Dispatcher(
        sessionmaker=sessionmaker,
        app_config=app_config,
        started_at=utcnow(),
        scheduler=scheduler,
        config_path=settings.config_path,
    )
    access = AccessMiddleware(settings.allowed_user_ids)
    dp.message.outer_middleware(access)
    dp.callback_query.outer_middleware(access)
    dp.include_router(router)
    dp.include_router(profiles_cmd.router)
    dp.include_router(channels_cmd.router)
    dp.include_router(cards_cmd.router)
    dp.include_router(settings_cmd.router)
    dp.include_router(history_cmd.router)
    dp.include_router(wizard.router)
    return dp


def build_telegram_reader(settings: Settings, app_config: AppConfig, sessionmaker,
                          skipped: dict[str, str]):
    """Чтение каналов — если источник включён и заданы TG_API_ID/TG_API_HASH."""
    src = app_config.sources.get("telegram")
    if src is None or not src.enabled:
        return None
    if not settings.tg_api_id or not settings.tg_api_hash:
        skipped["telegram"] = "нет TG_API_ID/TG_API_HASH в .env"
        log.warning("Telegram-каналы: не заданы TG_API_ID/TG_API_HASH — каналы не читаются")
        return None
    from jobbot.telegram.reader import TelegramReader
    from jobbot.telegram.telethon_gateway import TelethonGateway, create_client

    client = create_client(settings.tg_api_id, settings.tg_api_hash.get_secret_value())
    return TelegramReader(TelethonGateway(client), sessionmaker, app_config)


def _log_task_error(task: asyncio.Task) -> None:
    if not task.cancelled() and task.exception() is not None:
        log.error("Telegram-каналы: запуск не удался", exc_info=task.exception())


async def run_bot(settings: Settings, app_config: AppConfig) -> None:
    engine = create_engine(settings.db_url)
    sessionmaker = create_sessionmaker(engine)
    http_client = create_http_client()
    scheduler = create_scheduler()

    bot = Bot(
        token=settings.bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    dp = build_dispatcher(settings, app_config, sessionmaker, scheduler)
    reader = telegram_task = None
    try:
        await bot.set_my_commands(BOT_COMMANDS)

        async with sessionmaker() as session:
            profiles = await import_profiles(session, app_config, settings.allowed_user_ids)
        log.info("Профилей из config.yaml: %d", len(profiles))

        sources, skipped = build_sources(app_config, http_client, settings)
        dp["skipped_sources"] = skipped
        runtime = Runtime(
            scheduler=scheduler,
            sessionmaker=sessionmaker,
            app_config=app_config,
            sources=sources,
            sender=Sender(bot),
            fx_http=HttpFetcher(http_client, rate_limit_per_min=10),
            owner_ids=list(settings.allowed_user_ids),
            source_factory=lambda name: make_source(name, app_config, http_client,
                                                    RobotsChecker(http_client), settings),
            started_at=dp["started_at"],
        )
        dp["runtime"] = runtime
        await runtime.setup_jobs()
        scheduler.start()

        reader = build_telegram_reader(settings, app_config, sessionmaker, skipped)
        dp["telegram_reader"] = reader
        if reader is not None:
            reader.on_new = runtime.deliver_single_profiles
            runtime.telegram_title = app_config.sources["telegram"].title or "Telegram-каналы"
            telegram_task = asyncio.create_task(reader.start(), name="telegram-start")
            telegram_task.add_done_callback(_log_task_error)

        log.info("Бот запущен (long polling)")
        await dp.start_polling(bot)
    finally:
        if telegram_task is not None:
            telegram_task.cancel()
        if reader is not None:
            await reader.stop()
        if scheduler.running:
            scheduler.shutdown(wait=False)
        await http_client.aclose()
        await bot.session.close()
        await engine.dispose()
        log.info("Бот остановлен")


def main() -> int:
    settings = get_settings()
    app_config = load_app_config(settings.config_path)
    secrets = [s.get_secret_value()
               for s in (settings.bot_token, settings.tg_api_hash, settings.superjob_api_key) if s]
    setup_logging(app_config.logging.level, LOGS_DIR, secrets)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # не писать URL каждого запроса
    logging.getLogger("telethon").setLevel(logging.WARNING)

    if settings.bot_token is None:
        log.error("BOT_TOKEN не задан в .env")
        return 1
    if not settings.allowed_user_ids:
        log.warning("ALLOWED_USER_IDS пуст — бот будет всем отвечать «Бот приватный»")

    run_migrations(settings.db_url)
    log.info("Миграции БД применены")
    try:
        asyncio.run(run_bot(settings, app_config))
    except KeyboardInterrupt:
        pass
    except (TokenValidationError, TelegramUnauthorizedError):
        log.error("Telegram не принял BOT_TOKEN — проверьте токен в .env")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
