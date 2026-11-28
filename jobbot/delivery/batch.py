"""Доставка (раздел 5): пачка на интервал профиля или поштучно сразу; тихий режим.

Новые совпадения сначала ставятся в очередь (deliveries.status = queued), потом
отправляются по режиму профиля. Очередь копится в тихом режиме «Отложить» и при
срабатывании предохранителя поштучного режима — её отдаёт пачкой force_batch.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobbot.config import AppConfig
from jobbot.db.models import Delivery, Profile, User, Vacancy, VacancyLink, utcnow
from jobbot.delivery.cards import (
    CardLink,
    build_batch_messages,
    compact_card,
    format_date,
    full_card,
)
from jobbot.delivery.keyboards import batch_keyboard, card_keyboard
from jobbot.delivery.quiet import hour_bounds, quiet_state
from jobbot.delivery.sender import Sender
from jobbot.pipeline.filters import DEFAULT_CURRENCY, FilterContext, MatchResult, evaluate
from jobbot.profiles import filter_context, link_sources

log = logging.getLogger(__name__)

FIRST_RUN_LIMIT = 50  # раздел 8: первый запуск — не больше 50, архив не присылать
SINGLE_HOURLY_LIMIT = 20  # раздел 5: предохранитель поштучного режима


async def find_matches(
    session: AsyncSession, profile: Profile, upto_id: int, ctx: FilterContext,
    limit: int | None = None,
) -> list[tuple[Vacancy, MatchResult]]:
    """Совпадения среди вакансий с id в (last_vacancy_id, upto_id], ещё не отправленных.

    Водяной знак по id, а не по времени: SQLite выдаёт id в порядке записи, поэтому
    вакансия, закоммиченная после чтения, получит id > upto_id и попадёт в следующий раз.
    """
    already = exists().where(Delivery.profile_id == profile.id, Delivery.vacancy_id == Vacancy.id)
    stmt = select(Vacancy).where(~already, Vacancy.id <= upto_id)
    if profile.last_vacancy_id is not None:
        stmt = stmt.where(Vacancy.id > profile.last_vacancy_id)
    stmt = stmt.order_by(func.coalesce(Vacancy.published_at, Vacancy.first_seen_at).desc())
    candidates = list((await session.execute(stmt)).scalars())
    sources = await link_sources(session, [v.id for v in candidates])
    matched = []
    for v in candidates:
        result = evaluate(profile.filters or {}, v, sources.get(v.id, set()), ctx,
                          strict=profile.strict_unknown)
        if result.ok:
            matched.append((v, result))
    return matched[:limit] if limit else matched


async def _links(session: AsyncSession, vacancy_ids: list[int]) -> dict[int, list[VacancyLink]]:
    rows = await session.execute(
        select(VacancyLink).where(VacancyLink.vacancy_id.in_(vacancy_ids)).order_by(VacancyLink.id)
    )
    result: dict[int, list[VacancyLink]] = {}
    for link in rows.scalars():
        result.setdefault(link.vacancy_id, []).append(link)
    return result


def _source_title(app_config: AppConfig, name: str, url: str | None = None) -> str:
    if name == "telegram" and url and url.startswith("https://t.me/"):
        return "Telegram @" + url.removeprefix("https://t.me/").split("/", 1)[0]
    cfg = app_config.sources.get(name)
    return (cfg.title if cfg and cfg.title else name)


def card_links(links: list[VacancyLink], app_config: AppConfig) -> list[CardLink]:
    result, seen = [], set()
    for link in links:
        if link.source in seen:  # одна ссылка на источник, первая — основная
            continue
        seen.add(link.source)
        result.append(CardLink(_source_title(app_config, link.source, link.url), link.url))
    return result


def render_cards(
    matches: list[tuple[Vacancy, MatchResult]],
    links: dict[int, list[VacancyLink]],
    app_config: AppConfig,
    tz: ZoneInfo,
    currency: str,
) -> list[tuple[int, str]]:
    return [
        (v.id, compact_card(num, v, card_links(links.get(v.id, []), app_config), tz, currency,
                            result.salary_converted, result.unknown))
        for num, (v, result) in enumerate(matches, 1)
    ]


@dataclass
class DeliveryResult:
    sent: int = 0
    queued: int = 0  # осталось в очереди (тихий режим «Отложить» или предохранитель)
    fused_until: datetime | None = None  # поштучный режим перешёл на пачку до этого момента (UTC)


async def _queued(session: AsyncSession, profile: Profile, ctx: FilterContext
                  ) -> list[tuple[Delivery, Vacancy, MatchResult]]:
    """Очередь профиля, перепроверенная фильтром: компанию могли скрыть после постановки."""
    rows = (await session.execute(
        select(Delivery, Vacancy).join(Vacancy, Vacancy.id == Delivery.vacancy_id)
        .where(Delivery.profile_id == profile.id, Delivery.status == "queued")
        .order_by(func.coalesce(Vacancy.published_at, Vacancy.first_seen_at).desc(),
                  Vacancy.id.desc())
    )).all()
    sources = await link_sources(session, [v.id for _, v in rows])
    result = []
    for delivery, v in rows:
        match = evaluate(profile.filters or {}, v, sources.get(v.id, set()), ctx,
                         strict=profile.strict_unknown)
        if match.ok:
            result.append((delivery, v, match))
        else:
            await session.delete(delivery)  # отсеялась (скрыта компания/вакансия) — не слать
    return result


async def deliver_profile(
    profile_id: int,
    sessionmaker: async_sessionmaker,
    sender: Sender,
    app_config: AppConfig,
    now: datetime | None = None,
    force_batch: bool = False,
    note: str | None = None,
    ignore_quiet: bool = False,
    cap: int | None = None,
) -> DeliveryResult:
    """Новые совпадения → очередь → отправка по режиму профиля.

    force_batch — отдать всю очередь одной пачкой: конец тихого интервала «Отложить»,
      конец часа после предохранителя поштучного режима, догон после простоя, /now.
    note — пометка в заголовке пачки («за время простоя»).
    ignore_quiet — не откладывать (/now — пользователь сам попросил).
    cap — не больше стольких новых совпадений, остальное — архив (после /resume).
    """
    tick = now or utcnow()
    result = DeliveryResult()
    async with sessionmaker() as session:
        profile = await session.get(Profile, profile_id)
        if profile is None or not profile.enabled:
            return result
        user = await session.get(User, profile.user_id)
        if user is None or user.paused:
            return result

        first_run = profile.last_vacancy_id is None
        upto_id = await session.scalar(select(func.max(Vacancy.id))) or 0
        ctx = await filter_context(session, user, tick)
        limit = FIRST_RUN_LIMIT if first_run else cap
        for v, _ in await find_matches(session, profile, upto_id, ctx, limit):
            session.add(Delivery(profile_id=profile.id, vacancy_id=v.id, status="queued"))
        profile.last_vacancy_id = upto_id  # остаток сверх лимита первого запуска — архив
        await session.commit()

        queue = await _queued(session, profile, ctx)
        await session.commit()
        if not queue:
            return result

        quiet = None if ignore_quiet else quiet_state(profile, tick, user.timezone)
        if quiet == "defer":
            result.queued = len(queue)
            return result
        silent = quiet == "silent"
        links = await _links(session, [v.id for _, v, _ in queue])
        currency = (profile.filters or {}).get("currency") or DEFAULT_CURRENCY
        tz = ZoneInfo(user.timezone)

        if profile.delivery_mode == "single" and not force_batch:
            await _send_single(session, sender, app_config, profile, user, queue, links,
                               currency, tz, silent, tick, result)
        else:
            await _send_batch(session, sender, app_config, profile, user, queue, links,
                              currency, tz, silent, result, note)

        profile.last_delivered_at = tick
        await session.commit()
    log.info("Профиль %s: отправлено %d, в очереди %d", profile_id, result.sent, result.queued)
    return result


async def _send_single(session, sender, app_config, profile, user, queue, links, currency, tz,
                       silent, tick, result: DeliveryResult) -> None:
    hour_start, hour_end = hour_bounds(tick, user.timezone)
    sent_hour = await session.scalar(
        select(func.count()).select_from(Delivery).where(
            Delivery.profile_id == profile.id, Delivery.status != "queued",
            Delivery.sent_at >= hour_start)) or 0
    allowed = max(0, SINGLE_HOURLY_LIMIT - sent_hour)
    queue = list(reversed(queue))  # поштучно — в хронологическом порядке
    for delivery, v, match in queue[:allowed]:
        vlinks = card_links(links.get(v.id, []), app_config)
        text = full_card(v, vlinks, tz, currency, match.salary_converted, match.unknown,
                         profile_name=profile.name)
        message = await sender.send(
            user.telegram_id, text, disable_notification=silent,
            reply_markup=card_keyboard(delivery.id, has_company=bool(v.company)),
            preview_url=vlinks[0].url if vlinks else None)
        delivery.status, delivery.sent_at = "sent", utcnow()
        delivery.message_id = message.message_id
        await session.commit()
        result.sent += 1
    if len(queue) > allowed:
        result.queued = len(queue) - allowed
        result.fused_until = hour_end
        if sent_hour < SINGLE_HOURLY_LIMIT:  # сообщаем один раз — при переходе на пачку
            until = format_date(hour_end, tz)[-5:]
            await sender.send(user.telegram_id, (
                f"⚠️ <b>{escape(profile.name)}</b>: больше {SINGLE_HOURLY_LIMIT} вакансий за час — "
                f"до {until} присылаю их пачкой."), disable_notification=silent)


async def _send_batch(session, sender, app_config, profile, user, queue, links, currency, tz,
                      silent, result: DeliveryResult, note: str | None = None) -> None:
    by_vacancy = {v.id: d for d, v, _ in queue}
    cards = render_cards([(v, m) for _, v, m in queue], links, app_config, tz, currency)
    numbers = {vid: num for num, (vid, _) in enumerate(cards, 1)}
    for text, ids in build_batch_messages(profile.name, cards, note=note):
        keyboard = batch_keyboard([(numbers[vid], by_vacancy[vid].id) for vid in ids])
        message = await sender.send(user.telegram_id, text, disable_notification=silent,
                                    reply_markup=keyboard)
        for vid in ids:
            d = by_vacancy[vid]
            d.status, d.sent_at, d.message_id = "sent", utcnow(), message.message_id
        await session.commit()  # фиксируем отправленное сразу: сбой дальше не вызовет повтор
        result.sent += len(ids)
