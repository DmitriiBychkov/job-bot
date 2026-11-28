"""/history, /export (за флагами в /settings) и /export_config (раздел 6)."""

from __future__ import annotations

import csv
import io
from datetime import timedelta
from html import escape
from zoneinfo import ZoneInfo

import yaml
from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobbot.config import AppConfig, ProfileConfig
from jobbot.db.config_import import get_or_create_user
from jobbot.db.models import Delivery, Profile, User, Vacancy, VacancyLink, utcnow
from jobbot.delivery.batch import _links, render_cards
from jobbot.delivery.cards import build_batch_messages, format_date, format_salary
from jobbot.delivery.keyboards import batch_keyboard
from jobbot.pipeline.filters import DEFAULT_CURRENCY, evaluate
from jobbot.pipeline.text import fold
from jobbot.profiles import filter_context, link_sources

router = Router(name="history")

HISTORY_SHOWN = 20
HISTORY_SCAN = 3000  # сколько последних записей просматривать при поиске
STATUS_LABELS = {"sent": "отправлено", "favorite": "избранное", "hidden": "скрыто"}
PERIODS = {"7": "7 дней", "30": "30 дней", "90": "90 дней", "all": "всё время"}

HISTORY_OFF = ("🗂 История выключена. Включить — /settings → «История».\n"
               "После включения здесь видны все присланные вакансии с поиском: "
               "<code>/history qa</code>.")
EXPORT_OFF = ("📤 Экспорт выключен. Включить — /settings → «Экспорт», "
              "затем снова /export.")


async def _user(session: AsyncSession, telegram_id: int, app_config: AppConfig) -> User:
    return await get_or_create_user(session, telegram_id, app_config.defaults.timezone)


async def _delivered(session: AsyncSession, user: User, since=None, only_favorite=False,
                     limit: int | None = None) -> list[tuple[Delivery, Vacancy, Profile]]:
    stmt = (select(Delivery, Vacancy, Profile)
            .join(Vacancy, Vacancy.id == Delivery.vacancy_id)
            .join(Profile, Profile.id == Delivery.profile_id)
            .where(Profile.user_id == user.id, Delivery.status != "queued")
            .order_by(Delivery.sent_at.desc(), Delivery.id.desc()))
    if since is not None:
        stmt = stmt.where(Delivery.sent_at >= since)
    if only_favorite:
        stmt = stmt.where(Delivery.status == "favorite")
    if limit:
        stmt = stmt.limit(limit)
    return [tuple(r) for r in (await session.execute(stmt)).all()]


def _matches_query(v: Vacancy, query: str) -> bool:
    words = fold(query).split()
    haystack = fold(f"{v.title} {v.company or ''}")
    return all(w in haystack for w in words)


# --- /history -------------------------------------------------------------------------

@router.message(Command("history"))
async def cmd_history(message: Message, command: CommandObject, sessionmaker: async_sessionmaker,
                      app_config: AppConfig) -> None:
    query = (command.args or "").strip()
    async with sessionmaker() as session:
        user = await _user(session, message.from_user.id, app_config)
        await session.commit()
        if not user.history_enabled:
            await message.answer(HISTORY_OFF)
            return
        rows, seen = [], set()
        for d, v, p in await _delivered(session, user, limit=HISTORY_SCAN):
            if v.id in seen or (query and not _matches_query(v, query)):
                continue
            seen.add(v.id)  # одна вакансия в нескольких профилях — одна строка
            rows.append((d, v, p))
        if not rows:
            await message.answer(f"Ничего не нашлось по запросу «{escape(query)}»." if query else
                                 "История пуста: вакансии ещё не присылались.")
            return
        shown = rows[:HISTORY_SHOWN]
        ctx = await filter_context(session, user)
        sources = await link_sources(session, [v.id for _, v, _ in shown])
        matches = [(v, evaluate(p.filters or {}, v, sources.get(v.id, set()), ctx))
                   for _, v, p in shown]
        cards = render_cards(matches, await _links(session, [v.id for _, v, _ in shown]),
                             app_config, ZoneInfo(user.timezone), DEFAULT_CURRENCY)
    header = f"🗂 <b>История</b>" + (f" по запросу «{escape(query)}»" if query else "") + \
             f": {len(rows)}"
    if len(rows) > HISTORY_SHOWN:
        header += f", показаны последние {HISTORY_SHOWN}"
    by_vacancy = {v.id: d.id for d, v, _ in shown}
    numbers = {vid: num for num, (vid, _) in enumerate(cards, 1)}
    messages = build_batch_messages("", cards, header=header)
    for i, (text, ids) in enumerate(messages):
        if i == len(messages) - 1 and not query:
            text += "\n\n<i>Поиск: /history слово (по названию и компании).</i>"
        await message.answer(text, reply_markup=batch_keyboard(
            [(numbers[vid], by_vacancy[vid]) for vid in ids]))


# --- /export --------------------------------------------------------------------------------

def _export_keyboard(step: str, fmt: str = "", scope: str = ""):
    kb = InlineKeyboardBuilder()
    if step == "format":
        kb.button(text="CSV", callback_data="ex:csv")
        kb.button(text="XLSX (Excel)", callback_data="ex:xlsx")
    elif step == "scope":
        kb.button(text="Все присланные", callback_data=f"ex:{fmt}:all")
        kb.button(text="⭐ Избранное", callback_data=f"ex:{fmt}:fav")
    else:
        for key, label in PERIODS.items():
            kb.button(text=label, callback_data=f"ex:{fmt}:{scope}:{key}")
    kb.adjust(2)
    return kb.as_markup()


@router.message(Command("export"))
async def cmd_export(message: Message, sessionmaker: async_sessionmaker,
                     app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await _user(session, message.from_user.id, app_config)
        await session.commit()
    if not user.export_enabled:
        await message.answer(EXPORT_OFF)
        return
    await message.answer("📤 Экспорт: выберите формат.", reply_markup=_export_keyboard("format"))


COLUMNS = ("Отправлено", "Профиль", "Статус", "Название", "Компания", "Зарплата",
           "Зарплата от", "Зарплата до", "Валюта", "Период", "Формат", "Занятость", "Грейд",
           "Локация", "Язык", "Опубликовано", "Ссылка", "Все ссылки")


def export_rows(rows, links: dict[int, list[VacancyLink]], tz: ZoneInfo) -> list[list]:
    result = []
    for d, v, p in rows:
        vlinks = links.get(v.id, [])
        result.append([
            format_date(d.sent_at, tz) if d.sent_at else "", p.name,
            STATUS_LABELS.get(d.status, d.status), v.title, v.company or "",
            format_salary(v) or "", v.salary_from, v.salary_to, v.currency or "",
            v.salary_period or "", v.work_format or "", v.employment or "", v.grade or "",
            v.location or "", v.language or "",
            format_date(v.published_at, tz) if v.published_at else "",
            vlinks[0].url if vlinks else "", " ".join(link.url for link in vlinks),
        ])
    return result


def to_csv(rows: list[list]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")  # «;» и BOM — Excel с русской локалью открывает сразу
    writer.writerow(COLUMNS)
    writer.writerows(["" if c is None else c for c in r] for r in rows)
    return buf.getvalue().encode("utf-8-sig")


def to_xlsx(rows: list[list]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Вакансии"
    ws.append(COLUMNS)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for r in rows:
        ws.append(r)
    ws.freeze_panes = "A2"
    for col, width in zip("ABCDEFGHIJKLMNOPQR", (17, 16, 11, 45, 25, 22, 11, 11, 8, 8, 9, 10,
                                                   9, 22, 6, 17, 45, 60)):
        ws.column_dimensions[col].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@router.callback_query(F.data.startswith("ex:"))
async def on_export(query: CallbackQuery, sessionmaker: async_sessionmaker,
                    app_config: AppConfig) -> None:
    parts = query.data.split(":")[1:]
    async with sessionmaker() as session:
        user = await _user(session, query.from_user.id, app_config)
        await session.commit()
        if not user.export_enabled:
            await query.answer()
            await query.message.edit_text(EXPORT_OFF)
            return
        if len(parts) == 1:
            await query.answer()
            await query.message.edit_text(f"📤 {parts[0].upper()}: что выгрузить?",
                                          reply_markup=_export_keyboard("scope", parts[0]))
            return
        if len(parts) == 2:
            await query.answer()
            await query.message.edit_text("📤 За какой период?",
                                          reply_markup=_export_keyboard("period", *parts))
            return
        fmt, scope, period = parts[:3]
        since = None if period == "all" else utcnow() - timedelta(days=int(period))
        rows = await _delivered(session, user, since=since, only_favorite=scope == "fav")
        links = await _links(session, list({v.id for _, v, _ in rows}))
    await query.answer()
    tz = ZoneInfo(user.timezone)
    data = export_rows(rows, links, tz)
    content = to_xlsx(data) if fmt == "xlsx" else to_csv(data)
    name = f"jobbot_{'favorites' if scope == 'fav' else 'vacancies'}_{utcnow():%Y%m%d}.{fmt}"
    what = "избранного" if scope == "fav" else "присланных вакансий"
    await query.message.edit_text(f"📤 Выгрузка {what} за {PERIODS[period]}: {len(data)} строк.")
    await query.message.answer_document(BufferedInputFile(content, filename=name))


# --- /export_config --------------------------------------------------------------------------

def profile_to_config(profile: Profile, owner_telegram_id: int) -> dict:
    """Профиль в формате раздела profiles в config.yaml (проверяется той же схемой)."""
    data = {"name": profile.name, "user_id": owner_telegram_id, "enabled": profile.enabled}
    data.update(profile.filters or {})
    data["interval_min"] = profile.interval_min
    if profile.schedule_times:
        data["schedule_times"] = list(profile.schedule_times)
    data["delivery_mode"] = profile.delivery_mode
    if profile.quiet_from and profile.quiet_to:
        data["quiet_from"] = profile.quiet_from.strftime("%H:%M")
        data["quiet_to"] = profile.quiet_to.strftime("%H:%M")
        data["quiet_mode"] = profile.quiet_mode or "defer"
    if profile.strict_unknown:
        data["strict_unknown"] = True
    ProfileConfig.model_validate(data)  # выгрузка обязана импортироваться обратно
    return data


@router.message(Command("export_config"))
async def cmd_export_config(message: Message, sessionmaker: async_sessionmaker,
                            app_config: AppConfig) -> None:
    async with sessionmaker() as session:
        user = await _user(session, message.from_user.id, app_config)
        await session.commit()
        profiles = list((await session.execute(
            select(Profile).where(Profile.user_id == user.id).order_by(Profile.id))).scalars())
    body = {
        "channels": list(app_config.channels),
        "profiles": [profile_to_config(p, user.telegram_id) for p in profiles],
    }
    head = ("# Выгрузка настроек бота (/export_config).\n"
            "# Разделы channels и profiles можно перенести в config.yaml.\n"
            f"# Часовой пояс: {user.timezone}; история: {'вкл' if user.history_enabled else 'выкл'}; "
            f"экспорт: {'вкл' if user.export_enabled else 'выкл'}; "
            f"хранить историю: {user.history_retention_days} дней.\n")
    text = head + yaml.safe_dump(body, allow_unicode=True, sort_keys=False, width=100)
    await message.answer_document(
        BufferedInputFile(text.encode("utf-8"), filename="jobbot_config.yaml"),
        caption=f"Профилей: {len(profiles)}, каналов: {len(app_config.channels)}.")
