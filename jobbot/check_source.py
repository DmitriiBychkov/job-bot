"""Живая проверка источника: python -m jobbot.check_source <имя> [--hours 24]

Ничего не пишет в БД и не требует токена бота. Для telegram нужен вход через
python -m jobbot.tg_login; каналы читаются без подписки.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, timedelta

from jobbot.config import get_settings, load_app_config
from jobbot.db.models import utcnow
from jobbot.pipeline.normalize import normalize
from jobbot.sources.base import SourceQuery
from jobbot.sources.http import create_http_client
from jobbot.sources.registry import ADAPTERS, build_source
from jobbot.sources.robots import RobotsChecker


def _print_items(items, show: int) -> None:
    for item in items[:show]:
        salary = ""
        if item.salary_from or item.salary_to:
            salary = f" | {item.salary_from}–{item.salary_to} {item.currency}/{item.salary_period}"
        when = f"{item.published_at:%d.%m.%Y %H:%M} UTC" if item.published_at else "дата ?"
        fields = " ".join(f"{k}={v}" for k, v in (
            ("формат", item.work_format), ("грейд", item.grade), ("занятость", item.employment),
            ("язык", item.language)) if v)
        print(f"- {when} | {item.title} — {item.company}{salary} | {item.location or ''}"
              f"\n  {fields}\n  {item.url}")


async def check_telegram(hours: int, show: int, channels: list[str] | None) -> int:
    """Читает историю публичных каналов без подписки и без записи в БД."""
    from jobbot.telegram.parse import VacancyRules, parse_post
    from jobbot.telegram.reader import ChannelNotFound
    from jobbot.telegram.telethon_gateway import TelethonGateway, create_client

    settings = get_settings()
    app_config = load_app_config(settings.config_path)
    if not settings.tg_api_id or not settings.tg_api_hash:
        print("ОШИБКА: нет TG_API_ID/TG_API_HASH в .env")
        return 1
    gateway = TelethonGateway(create_client(settings.tg_api_id,
                                            settings.tg_api_hash.get_secret_value()))
    if not await gateway.connect():
        print("ОШИБКА: не выполнен вход — запустите python -m jobbot.tg_login")
        await gateway.disconnect()
        return 1
    rules = VacancyRules(app_config.telegram)
    since = (utcnow() - timedelta(hours=hours)).replace(tzinfo=UTC)
    code = 0
    try:
        for name in channels or app_config.channels:
            try:
                info = await gateway.resolve(name)
                posts = await gateway.history(name, 0, since, 300)
            except ChannelNotFound as exc:
                print(f"@{name}: ОШИБКА — {exc}")
                code = 1
                continue
            raw = [r for r in (parse_post(p, rules) for p in posts) if r]
            items = [n for n in (normalize(r) for r in raw) if n]
            joined = "подписан" if info.joined else "не подписан"
            print(f"\n@{name} ({info.title}, {joined}): постов за {hours} ч — {len(posts)}, "
                  f"вакансий — {len(items)}")
            _print_items(items, show)
    finally:
        await gateway.disconnect()
    return code


async def check(name: str, hours: int, show: int) -> int:
    settings = get_settings()
    app_config = load_app_config(settings.config_path)
    async with create_http_client() as client:
        source = build_source(name, app_config, client, RobotsChecker(client), settings,
                              retry_delays=())
        since = utcnow() - timedelta(hours=hours)
        try:
            raw = await source.fetch(since, SourceQuery())
        except Exception as exc:
            print(f"ОШИБКА: {type(exc).__name__}: {exc}")
            return 1
    items = [n for n in (normalize(r) for r in raw) if n]
    print(f"{source.title}: вакансий за {hours} ч — {len(raw)}, после нормализации — {len(items)}")
    for item in items[:show]:
        salary = ""
        if item.salary_from or item.salary_to:
            salary = f" | {item.salary_from}–{item.salary_to} {item.currency}/{item.salary_period}"
        when = f"{item.published_at:%d.%m.%Y %H:%M} UTC" if item.published_at else "дата ?"
        fields = " ".join(f"{k}={v}" for k, v in (
            ("формат", item.work_format), ("грейд", item.grade), ("занятость", item.employment),
            ("язык", item.language)) if v)
        print(f"- {when} | {item.title} — {item.company}{salary} | {item.location or ''}"
              f"\n  {fields}\n  {item.url}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Живая проверка источника вакансий")
    parser.add_argument("name", choices=sorted([*ADAPTERS, "telegram"]))
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--show", type=int, default=5)
    parser.add_argument("--channel", action="append",
                        help="для telegram: проверить только этот канал (можно несколько раз)")
    args = parser.parse_args()
    if args.name == "telegram":
        return asyncio.run(check_telegram(args.hours, args.show, args.channel))
    return asyncio.run(check(args.name, args.hours, args.show))


if __name__ == "__main__":
    sys.exit(main())
