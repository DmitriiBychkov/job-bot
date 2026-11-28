"""Реестр адаптеров: имя источника в config.yaml → класс."""

from __future__ import annotations

import logging

import httpx

from jobbot.config import AppConfig, Settings
from jobbot.sources.base import BaseSource
from jobbot.sources.habr_career import HabrCareerSource
from jobbot.sources.hr_ge import HrGeSource
from jobbot.sources.http import HttpFetcher
from jobbot.sources.remoteok import RemoteOkSource
from jobbot.sources.remotive import RemotiveSource
from jobbot.sources.robots import RobotsChecker
from jobbot.sources.superjob import SuperJobSource
from jobbot.sources.weworkremotely import WeWorkRemotelySource

log = logging.getLogger(__name__)

ADAPTERS: dict[str, type[BaseSource]] = {
    cls.name: cls
    for cls in (RemoteOkSource, RemotiveSource, WeWorkRemotelySource, HabrCareerSource,
                SuperJobSource, HrGeSource)
}
# Источники из ТЗ без адаптера — с причиной, её показывает /status
UNAVAILABLE = {
    "jobs_ge": "отложен в v2: сайт отвечает 410 на запросы не из браузера, обход запрещён ТЗ",
}
TELEGRAM = "telegram"  # не опрашивается: посты приходят событиями (jobbot.telegram.reader)


def build_source(name: str, app_config: AppConfig, client: httpx.AsyncClient,
                 robots: RobotsChecker | None, settings: Settings | None,
                 retry_delays: tuple[float, ...] | None = None) -> BaseSource:
    cfg = app_config.sources.get(name)
    rate = cfg.rate_limit_per_min if cfg else 30
    http = (HttpFetcher(client, rate) if retry_delays is None
            else HttpFetcher(client, rate, retry_delays=retry_delays))
    cls = ADAPTERS[name]
    if cls is SuperJobSource:
        key = settings.superjob_api_key.get_secret_value() if settings and settings.superjob_api_key else None
        return SuperJobSource(http, robots, api_key=key)
    return cls(http, robots)


def build_sources(
    app_config: AppConfig, client: httpx.AsyncClient, settings: Settings | None = None,
) -> tuple[dict[str, BaseSource], dict[str, str]]:
    """→ (включённые источники с адаптером, {имя: почему не опрашивается})."""
    robots = RobotsChecker(client) if client is not None else None
    sources: dict[str, BaseSource] = {}
    skipped: dict[str, str] = {}
    for name in app_config.enabled_sources():
        if name == TELEGRAM:
            continue
        try:
            sources[name] = make_source(name, app_config, client, robots, settings)
        except LookupError as exc:
            skipped[name] = str(exc)
            log.warning("Источник %s не опрашивается: %s", name, exc)
    return sources, skipped


def make_source(name: str, app_config: AppConfig, client: httpx.AsyncClient,
                robots: RobotsChecker | None, settings: Settings | None) -> BaseSource:
    """Адаптер источника; LookupError — с причиной, почему его нельзя опрашивать."""
    if name not in ADAPTERS:
        raise LookupError(UNAVAILABLE.get(name, "нет адаптера"))
    if name == "superjob" and not (settings and settings.superjob_api_key):
        raise LookupError("нет ключа SUPERJOB_API_KEY в .env")
    return build_source(name, app_config, client, robots, settings)
