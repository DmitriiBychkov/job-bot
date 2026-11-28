"""Кнопки под вакансиями, /favorites и /hidden (раздел 6).

- «Интересно» — в избранное, кнопка меняется на «⭐ В избранном» (повторное нажатие — убрать).
- «Скрыть» — сообщение сворачивается до одной строки; дубли вакансии больше не приходят.
- «Скрыть компанию» — в исключения всех профилей; «Отменить» доступна 30 секунд.
- Номер под пачкой — полная карточка этой вакансии с теми же кнопками.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from html import escape
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobbot.config import AppConfig
from jobbot.db.config_import import get_or_create_user
from jobbot.db.models import Delivery, HiddenCompany, Profile, User, Vacancy, utcnow
from jobbot.delivery.batch import _links, card_links, render_cards
from jobbot.delivery.cards import build_batch_messages, full_card, hidden_line
from jobbot.delivery.keyboards import (
    FAV,
    HIDE,
    HIDE_CO,
    OPEN,
    UNDO_CO,
    UNHIDE_CO,
    batch_keyboard,
    card_keyboard,
    undo_keyboard,
)
from jobbot.pipeline.dedup import normalize_company
from jobbot.pipeline.filters import DEFAULT_CURRENCY, evaluate
from jobbot.profiles import filter_context, link_sources

log = logging.getLogger(__name__)
router = Router(name="cards")

UNDO_SECONDS = 30
FAVORITES_LIMIT = 30


async def _user(session: AsyncSession, telegram_id: int, app_config: AppConfig) -> User:
    return await get_or_create_user(session, telegram_id, app_config.defaults.timezone)


async def _own_delivery(session: AsyncSession, user: User, delivery_id: str
                        ) -> tuple[Delivery, Vacancy, Profile] | None:
    """Доставка, только если она принадлежит профилю этого пользователя."""
    if not delivery_id.isdigit():
        return None
    row = (await session.execute(
        select(Delivery, Vacancy, Profile)
        .join(Vacancy, Vacancy.id == Delivery.vacancy_id)
        .join(Profile, Profile.id == Delivery.profile_id)
        .where(Delivery.id == int(delivery_id), Profile.user_id == user.id)
    )).first()
    return tuple(row) if row else None


async def _full_card_text(session: AsyncSession, user: User, delivery: Delivery, v: Vacancy,
                          profile: Profile, app_config: AppConfig) -> tuple[str, str | None]:
    ctx = await filter_context(session, user)
    sources = await link_sources(session, [v.id])
    match = evaluate(profile.filters or {}, v, sources.get(v.id, set()), ctx)
    links = card_links((await _links(session, [v.id])).get(v.id, []), app_config)
    currency = (profile.filters or {}).get("currency") or DEFAULT_CURRENCY
    text = full_card(v, links, ZoneInfo(user.timezone), currency, match.salary_converted,
                     match.unknown, profile_name=profile.name)
    return text, links[0].url if links else None


@router.callback_query(F.data.startswith(OPEN))
async def on_open(query: CallbackQuery, sessionmaker: async_sessionmaker,
                  app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await _user(session, query.from_user.id, app_config)
        found = await _own_delivery(session, user, query.data.removeprefix(OPEN))
        if found is None:
            await query.answer("Вакансия не найдена")
            return
        delivery, v, profile = found
        text, preview = await _full_card_text(session, user, delivery, v, profile, app_config)
        await session.commit()
    await query.answer()
    if delivery.status == "hidden":
        await query.message.answer(hidden_line(v))
        return
    await query.message.answer(
        text, reply_markup=card_keyboard(delivery.id, delivery.status == "favorite", bool(v.company)),
        link_preview_options=(LinkPreviewOptions(url=preview) if preview
                              else LinkPreviewOptions(is_disabled=True)))


@router.callback_query(F.data.startswith(FAV))
async def on_favorite(query: CallbackQuery, sessionmaker: async_sessionmaker,
                      app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await _user(session, query.from_user.id, app_config)
        found = await _own_delivery(session, user, query.data.removeprefix(FAV))
        if found is None:
            await query.answer("Вакансия не найдена")
            return
        delivery, v, _ = found
        favorite = delivery.status != "favorite"
        delivery.status = "favorite" if favorite else "sent"
        await session.commit()
    await query.answer("Добавлено в избранное" if favorite else "Убрано из избранного")
    await query.message.edit_reply_markup(
        reply_markup=card_keyboard(delivery.id, favorite, bool(v.company)))


@router.callback_query(F.data.startswith(HIDE_CO))
async def on_hide_company(query: CallbackQuery, sessionmaker: async_sessionmaker,
                          app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await _user(session, query.from_user.id, app_config)
        found = await _own_delivery(session, user, query.data.removeprefix(HIDE_CO))
        if found is None or not found[1].company:
            await query.answer("Компания не указана")
            return
        company = found[1].company
        normalized = normalize_company(company)
        hidden = await session.scalar(select(HiddenCompany).where(
            HiddenCompany.user_id == user.id, HiddenCompany.company_normalized == normalized))
        if hidden is None:
            hidden = HiddenCompany(user_id=user.id, company_normalized=normalized, company=company,
                                   created_at=utcnow())
            session.add(hidden)
        else:
            hidden.created_at = utcnow()
        await session.commit()
        log.info("Скрыта компания: %s", normalized)
    await query.answer()
    reply = await query.message.answer(
        f"🚫 Компания <b>{escape(company)}</b> скрыта во всех профилях. Вернуть — /hidden.",
        reply_markup=undo_keyboard(hidden.id))
    if query.bot is not None:  # через 30 с кнопка «Отменить» исчезает
        asyncio.create_task(_drop_undo(query.bot, reply.chat.id, reply.message_id))


async def _drop_undo(bot, chat_id: int, message_id: int) -> None:
    await asyncio.sleep(UNDO_SECONDS)
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id,
                                            reply_markup=None)
    except Exception:  # сообщение уже изменено или удалено — не страшно
        pass


@router.callback_query(F.data.startswith(UNDO_CO))
async def on_undo_company(query: CallbackQuery, sessionmaker: async_sessionmaker,
                          app_config: AppConfig) -> None:
    hidden_id = query.data.removeprefix(UNDO_CO)
    async with sessionmaker() as session:
        user = await _user(session, query.from_user.id, app_config)
        hidden = await session.get(HiddenCompany, int(hidden_id)) if hidden_id.isdigit() else None
        if hidden is None or hidden.user_id != user.id:
            await query.answer("Уже отменено")
            await query.message.edit_reply_markup(reply_markup=None)
            return
        if hidden.created_at and utcnow() - hidden.created_at > timedelta(seconds=UNDO_SECONDS):
            await query.answer("Время на отмену вышло — вернуть можно в /hidden", show_alert=True)
            await query.message.edit_reply_markup(reply_markup=None)
            return
        name = hidden.company or hidden.company_normalized
        await session.delete(hidden)
        await session.commit()
    await query.answer("Отменено")
    await query.message.edit_text(f"↩️ Компания <b>{escape(name)}</b> снова показывается.")


@router.callback_query(F.data.startswith(HIDE))
async def on_hide(query: CallbackQuery, sessionmaker: async_sessionmaker,
                  app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await _user(session, query.from_user.id, app_config)
        found = await _own_delivery(session, user, query.data.removeprefix(HIDE))
        if found is None:
            await query.answer("Вакансия не найдена")
            return
        delivery, v, _ = found
        delivery.status = "hidden"
        await session.commit()
    await query.answer("Скрыто")
    await query.message.edit_text(hidden_line(v), reply_markup=None)


# --- /favorites ---------------------------------------------------------------------

@router.message(Command("favorites"))
async def cmd_favorites(message: Message, sessionmaker: async_sessionmaker,
                        app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await _user(session, message.from_user.id, app_config)
        latest = (
            select(Delivery.vacancy_id, func.max(Delivery.id).label("did"))
            .join(Profile, Profile.id == Delivery.profile_id)
            .where(Profile.user_id == user.id, Delivery.status == "favorite")
            .group_by(Delivery.vacancy_id).subquery()
        )
        rows = (await session.execute(
            select(Delivery, Vacancy, Profile)
            .join(latest, latest.c.did == Delivery.id)
            .join(Vacancy, Vacancy.id == Delivery.vacancy_id)
            .join(Profile, Profile.id == Delivery.profile_id)
            .order_by(Delivery.sent_at.desc(), Delivery.id.desc())
        )).all()
        total = len(rows)
        rows = rows[:FAVORITES_LIMIT]
        if not rows:
            await session.commit()
            await message.answer("⭐ Избранное пусто. Нажмите «Интересно» под вакансией, "
                                 "чтобы сохранить её сюда.")
            return
        ctx = await filter_context(session, user)
        sources = await link_sources(session, [v.id for _, v, _ in rows])
        matches = [(v, evaluate(p.filters or {}, v, sources.get(v.id, set()), ctx))
                   for _, v, p in rows]
        links = await _links(session, [v.id for _, v, _ in rows])
        currency = next(((p.filters or {}).get("currency") for _, _, p in rows
                         if (p.filters or {}).get("currency")), DEFAULT_CURRENCY)
        cards = render_cards(matches, links, app_config, ZoneInfo(user.timezone), currency)
        await session.commit()
    by_vacancy = {v.id: d.id for d, v, _ in rows}
    numbers = {vid: num for num, (vid, _) in enumerate(cards, 1)}
    messages = build_batch_messages("", cards, header=f"⭐ <b>Избранное</b>: {total}")
    for i, (text, ids) in enumerate(messages):
        if i == len(messages) - 1 and total > FAVORITES_LIMIT:
            text += f"\n\n<i>Показаны последние {FAVORITES_LIMIT} из {total}.</i>"
        await message.answer(text, reply_markup=batch_keyboard(
            [(numbers[vid], by_vacancy[vid]) for vid in ids]))


# --- /hidden ---------------------------------------------------------------------------

def render_hidden(rows: list[HiddenCompany]) -> tuple[str, InlineKeyboardMarkup | None]:
    if not rows:
        return "Скрытых компаний нет. Скрыть — кнопкой «Скрыть компанию» под вакансией.", None
    lines = [f"<b>Скрытые компании ({len(rows)})</b>",
             "Их вакансии не приходят ни в один профиль. Нажмите, чтобы вернуть:"]
    buttons = [[InlineKeyboardButton(text=f"↩ {h.company or h.company_normalized}"[:60],
                                     callback_data=f"{UNHIDE_CO}{h.id}")] for h in rows]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def _hidden_rows(session: AsyncSession, user: User) -> list[HiddenCompany]:
    return list((await session.execute(
        select(HiddenCompany).where(HiddenCompany.user_id == user.id)
        .order_by(HiddenCompany.company_normalized))).scalars())


@router.message(Command("hidden"))
async def cmd_hidden(message: Message, sessionmaker: async_sessionmaker,
                     app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await _user(session, message.from_user.id, app_config)
        rows = await _hidden_rows(session, user)
        await session.commit()
    text, markup = render_hidden(rows)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith(UNHIDE_CO))
async def on_unhide(query: CallbackQuery, sessionmaker: async_sessionmaker,
                    app_config: AppConfig) -> None:
    hidden_id = query.data.removeprefix(UNHIDE_CO)
    async with sessionmaker() as session:
        user = await _user(session, query.from_user.id, app_config)
        hidden = await session.get(HiddenCompany, int(hidden_id)) if hidden_id.isdigit() else None
        if hidden is not None and hidden.user_id == user.id:
            name = hidden.company or hidden.company_normalized
            await session.delete(hidden)
            await query.answer(f"{name} снова показывается")
        else:
            await query.answer("Уже возвращена")
        await session.commit()
        rows = await _hidden_rows(session, user)
    text, markup = render_hidden(rows)
    await query.message.edit_text(text, reply_markup=markup)
