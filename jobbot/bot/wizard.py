"""Мастер создания и изменения профиля (раздел 6): 14 шагов + сводка.

Каждый шаг — с кнопками «Пропустить», «Назад», «Отмена». «Пропустить» оставляет фильтр
пустым (он не ограничивает выборку). Из сводки можно перейти к любому шагу и вернуться.
Callback-данные: wz:<шаг>:<действие>[:<значение>].
"""

from __future__ import annotations

import logging
from datetime import date
from html import escape
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from jobbot.config import AppConfig
from jobbot.db.config_import import get_or_create_user
from jobbot.db.models import Profile, VacancyLink
from jobbot.delivery.batch import render_cards
from jobbot.pipeline.filters import parse_keywords
from jobbot.pipeline.fx import CURRENCIES
from jobbot.profiles import (
    AGE_OPTIONS,
    DELIVERY_LABELS,
    EMPLOYMENT_LABELS,
    FORMAT_LABELS,
    GRADE_HINT,
    GRADE_LABELS,
    INTERVAL_LABELS,
    LANGUAGE_LABELS,
    QUICK_LOCATIONS,
    QUIET_MODE_LABELS,
    age_text,
    apply_draft,
    empty_draft,
    frequency_text,
    parse_date,
    parse_interval,
    parse_salary,
    parse_times,
    quiet_text,
    salary_text,
    sources_text,
    summary_text,
    trial_search,
)

log = logging.getLogger(__name__)
router = Router(name="wizard")

STEPS = (
    "name", "keywords", "exclude", "grades", "formats", "locations", "salary", "languages",
    "employment", "age", "sources", "frequency", "delivery", "quiet",
)
SUMMARY = "summary"
TITLES = {
    "name": "Название", "keywords": "Ключевые слова", "exclude": "Слова-исключения",
    "grades": "Грейд", "formats": "Формат работы", "locations": "Локация",
    "salary": "Зарплата", "languages": "Язык вакансии", "employment": "Тип занятости",
    "age": "Давность публикации", "sources": "Источники", "frequency": "Частота обновления",
    "delivery": "Режим доставки", "quiet": "Тихий режим",
}
MULTI = {  # шаг → (ключ в filters, варианты)
    "grades": ("grades", GRADE_LABELS),
    "formats": ("formats", FORMAT_LABELS),
    "languages": ("languages", LANGUAGE_LABELS),
    "employment": ("employment", EMPLOYMENT_LABELS),
}
MAX_NAME = 64


class Wizard(StatesGroup):
    active = State()


# --- Отрисовка шагов -------------------------------------------------------

def _mark(on: bool, label: str) -> str:
    return f"✅ {label}" if on else label


def _nav(kb: InlineKeyboardBuilder, step: str, done: bool = False) -> None:
    if done:
        kb.button(text="Готово ➡️", callback_data=f"wz:{step}:done")
    kb.button(text="Пропустить", callback_data=f"wz:{step}:skip")
    kb.button(text="⬅️ Назад", callback_data=f"wz:{step}:back")
    kb.button(text="✖️ Отмена", callback_data=f"wz:{step}:cancel")


def render_step(step: str, draft: dict, app_config: AppConfig) -> tuple[str, InlineKeyboardMarkup]:
    f = draft["filters"]
    kb = InlineKeyboardBuilder()
    number = STEPS.index(step) + 1
    head = f"<b>Шаг {number}/{len(STEPS)} — {TITLES[step]}</b>\n\n"

    if step == "name":
        text = "Как назвать профиль? Например: «QA удалёнка» или «Продакт Батуми»."
        if draft.get("name"):
            text += f"\n\nСейчас: <b>{escape(draft['name'])}</b>"
            _nav(kb, step, done=True)
            kb.adjust(1, 3)
        else:
            _nav(kb, step)
            kb.adjust(3)
        return head + text, kb.as_markup()

    if step in ("keywords", "exclude"):
        if step == "keywords":
            text = ("Напишите ключевые слова через запятую, например:\n"
                    "<code>qa, тестировщик, test engineer</code>\n\n"
                    "Достаточно любого слова; «+слово» делает слово обязательным. "
                    "Совет: добавьте синонимы на русском и английском.")
            title_only = f.get("search_in") == "title"
            kb.button(text=_mark(not title_only, "В названии и описании"),
                      callback_data=f"wz:{step}:s:all")
            kb.button(text=_mark(title_only, "Только в названии"),
                      callback_data=f"wz:{step}:s:title")
            extra = 2
        else:
            text = ("Напишите слова-исключения через запятую, например:\n"
                    "<code>стажёр, 1С, геймдев</code>\n\n"
                    "Вакансия с любым из них в названии или описании будет отброшена.")
            extra = 0
        current = f.get(step) or []
        if current:
            text += f"\n\nСейчас: <b>{escape(', '.join(current))}</b>"
        _nav(kb, step, done=bool(current))
        kb.adjust(*([1] * extra), *([1] if current else []), 3)
        return head + text, kb.as_markup()

    if step in MULTI:
        key, labels = MULTI[step]
        chosen = f.get(key) or []
        for value, label in labels.items():
            kb.button(text=_mark(value in chosen, label), callback_data=f"wz:{step}:t:{value}")
        kb.button(text=_mark(not chosen, "Не важно"), callback_data=f"wz:{step}:t:any")
        text = "Отметьте подходящие варианты (можно несколько)."
        if step == "grades":
            text += f"\n\n💡 {GRADE_HINT}"
        _nav(kb, step, done=True)
        n = len(labels) + 1
        kb.adjust(*([2] * (n // 2)), *([1] if n % 2 else []), 1, 3)
        return head + text, kb.as_markup()

    if step == "locations":
        chosen = f.get("locations") or []
        for loc in QUICK_LOCATIONS:
            kb.button(text=_mark(loc in chosen, loc), callback_data=f"wz:{step}:t:{loc}")
        kb.button(text=_mark(not chosen, "Любая"), callback_data=f"wz:{step}:t:any")
        text = ("Выберите кнопками или напишите города и страны через запятую.\n"
                "Для удалёнки страна берётся из выбранного (Батуми → Грузия): вакансии "
                "с ограничением «US only» и т.п. отсеются.")
        if chosen:
            text += f"\n\nСейчас: <b>{escape(', '.join(chosen))}</b>"
        _nav(kb, step, done=True)
        kb.adjust(2, 2, 1, 1, 3)
        return head + text, kb.as_markup()

    if step == "salary":
        currency = f.get("currency") or "USD"
        for code in CURRENCIES:
            kb.button(text=_mark(code == currency, code), callback_data=f"wz:{step}:s:{code}")
        show = f.get("show_no_salary", True)
        kb.button(text=("Без зарплаты: показывать" if show else "Без зарплаты: скрывать"),
                  callback_data=f"wz:{step}:nosal")
        text = ("Напишите минимальную зарплату в месяц, например <code>2500</code> "
                "или <code>200000 руб</code>, и выберите валюту.\n"
                "Сравнивается верхняя граница вилки после пересчёта в месяц и в выбранную "
                "валюту по курсу ЦБ.\n\n"
                f"Сейчас: <b>{escape(salary_text(f))}</b>")
        _nav(kb, step, done=True)
        kb.adjust(4, 1, 1, 3)
        return head + text, kb.as_markup()

    if step == "age":
        for hours, label in AGE_OPTIONS.items():
            kb.button(text=_mark(f.get("max_age_hours") == hours and not f.get("since_date"),
                                 label), callback_data=f"wz:{step}:s:{hours}")
        text = ("Насколько свежие вакансии присылать? Выберите или напишите дату "
                "<code>ДД.ММ.ГГГГ</code> — «с даты».\n\n"
                f"Сейчас: <b>{escape(age_text(f))}</b>")
        _nav(kb, step, done=True)
        kb.adjust(5, 1, 3)
        return head + text, kb.as_markup()

    if step == "sources":
        chosen = f.get("sources") or []
        enabled = app_config.enabled_sources()
        for name, src in enabled.items():
            kb.button(text=_mark(name in chosen, src.title or name),
                      callback_data=f"wz:{step}:t:{name}")
        kb.button(text=_mark(not chosen, "Все"), callback_data=f"wz:{step}:t:any")
        text = ("Из каких источников присылать?\n\n"
                f"Сейчас: <b>{escape(sources_text(f, app_config))}</b>")
        _nav(kb, step, done=True)
        n = len(enabled) + 1
        kb.adjust(*([2] * (n // 2)), *([1] if n % 2 else []), 1, 3)
        return head + text, kb.as_markup()

    if step == "frequency":
        for minutes, label in INTERVAL_LABELS.items():
            on = not draft.get("schedule_times") and draft.get("interval_min") == minutes
            kb.button(text=_mark(on, label), callback_data=f"wz:{step}:s:{minutes}")
        text = ("Как часто присылать подборку? Выберите или напишите время, например "
                "<code>09:00, 18:00</code> (ваш часовой пояс).\n\n"
                f"Сейчас: <b>{escape(frequency_text(draft))}</b>")
        _nav(kb, step, done=True)
        kb.adjust(4, 3, 1, 3)
        return head + text, kb.as_markup()

    if step == "delivery":
        for mode, label in DELIVERY_LABELS.items():
            kb.button(text=_mark(draft.get("delivery_mode") == mode, label),
                      callback_data=f"wz:{step}:s:{mode}")
        text = ("«Пачка» — одно сообщение-дайджест за интервал (до 10 вакансий).\n"
                "«Поштучно» — каждая вакансия сразу отдельным сообщением; подходит для "
                "строгих фильтров. Если за час больше 20 — до конца часа бот перейдёт на пачку.")
        _nav(kb, step, done=True)
        kb.adjust(2, 1, 3)
        return head + text, kb.as_markup()

    if step == "quiet":
        kb.button(text=_mark(not draft.get("quiet_from"), "Выкл"), callback_data=f"wz:{step}:off")
        if draft.get("quiet_from"):
            for mode, label in QUIET_MODE_LABELS.items():
                kb.button(text=_mark((draft.get("quiet_mode") or "defer") == mode, label),
                          callback_data=f"wz:{step}:s:{mode}")
        text = ("Напишите интервал тишины, например <code>23:00-08:00</code>, и выберите:\n"
                "«Отложить» — вакансии придут одной пачкой в конце интервала;\n"
                "«Без звука» — придут сразу, но без уведомления.\n\n"
                f"Сейчас: <b>{escape(quiet_text(draft))}</b>")
        _nav(kb, step, done=True)
        kb.adjust(1, *([2] if draft.get("quiet_from") else []), 1, 3)
        return head + text, kb.as_markup()

    raise ValueError(step)


def render_summary(draft: dict, app_config: AppConfig, extra: str = "",
                   suggest_single: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardBuilder()
    kb.button(text="🔍 Пробный поиск", callback_data="wz:summary:trial")
    kb.button(text=("Строгий режим: вкл" if draft.get("strict_unknown") else "Строгий режим: выкл"),
              callback_data="wz:summary:strict")
    if suggest_single:
        kb.button(text="Переключить на «поштучно»", callback_data="wz:summary:single")
    kb.button(text="✏️ Изменить шаг…", callback_data="wz:summary:menu")
    kb.button(text="💾 Сохранить и включить", callback_data="wz:summary:save")
    kb.button(text="⬅️ Назад", callback_data="wz:summary:back")
    kb.button(text="✖️ Отмена", callback_data="wz:summary:cancel")
    kb.adjust(1, 1, *([1] if suggest_single else []), 1, 1, 2)
    text = "<b>Сводка профиля</b>\n\n" + summary_text(draft, app_config)
    if extra:
        text += "\n\n" + extra
    return text, kb.as_markup()


def render_menu() -> tuple[str, InlineKeyboardMarkup]:
    kb = InlineKeyboardBuilder()
    for step in STEPS:
        kb.button(text=TITLES[step], callback_data=f"wz:summary:goto:{step}")
    kb.button(text="⬅️ К сводке", callback_data="wz:summary:show")
    kb.adjust(2, 2, 2, 2, 2, 2, 2, 1)
    return "Какой шаг изменить?", kb.as_markup()


# --- Вспомогательное -------------------------------------------------------

async def _show(target: Message | CallbackQuery, text: str, markup, edit: bool) -> Message:
    """edit=True — переписать сообщение с кнопками; иначе отправить новое."""
    if edit and isinstance(target, CallbackQuery) and target.message:
        try:
            return await target.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return target.message
            raise
    message = target.message if isinstance(target, CallbackQuery) else target
    return await message.answer(text, reply_markup=markup)


async def show_current(target, state: FSMContext, app_config: AppConfig, edit: bool,
                       extra: str = "", suggest_single: bool = False) -> None:
    data = await state.get_data()
    step, draft = data["step"], data["draft"]
    if step == SUMMARY:
        text, markup = render_summary(draft, app_config, extra, suggest_single)
    else:
        text, markup = render_step(step, draft, app_config)
    if not edit and data.get("msg_id") and isinstance(target, Message) and target.bot:
        try:  # убрать кнопки у предыдущего сообщения мастера
            await target.bot.edit_message_reply_markup(
                chat_id=target.chat.id, message_id=data["msg_id"], reply_markup=None)
        except (TelegramBadRequest, RuntimeError):
            pass  # старое сообщение уже удалено или недоступно — не страшно
    sent = await _show(target, text, markup, edit)
    await state.update_data(msg_id=sent.message_id)


async def start_wizard(message: Message, state: FSMContext, app_config: AppConfig,
                       draft: dict | None = None, profile_id: int | None = None) -> None:
    await state.set_state(Wizard.active)
    editing = draft is not None
    await state.set_data({
        "draft": draft or empty_draft(),
        "step": SUMMARY if editing else STEPS[0],
        "profile_id": profile_id,
        "jump": editing,  # при изменении — шаги открываются из сводки
        "msg_id": None,
    })
    if not editing:
        await message.answer("Создаём профиль поиска. Его можно будет изменить в /profiles.")
    await show_current(message, state, app_config, edit=False)


async def _go(state: FSMContext, step: str) -> None:
    await state.update_data(step=step)


async def _next(state: FSMContext) -> None:
    data = await state.get_data()
    step = data["step"]
    if data.get("jump") or step == STEPS[-1]:
        await _go(state, SUMMARY)
    else:
        await _go(state, STEPS[STEPS.index(step) + 1])


async def _back(state: FSMContext) -> None:
    data = await state.get_data()
    step = data["step"]
    if step == SUMMARY:
        await _go(state, STEPS[-1])
    elif data.get("jump"):
        await _go(state, SUMMARY)
    elif STEPS.index(step) > 0:
        await _go(state, STEPS[STEPS.index(step) - 1])


def _skip(step: str, draft: dict) -> None:
    """«Пропустить» — фильтр шага пустой, остальное по умолчанию."""
    f = draft["filters"]
    if step == "name":
        return  # имя подставится при сохранении
    if step in ("keywords", "exclude", "locations", "sources"):
        f.pop(step, None)
        if step == "keywords":
            f["search_in"] = "all"
    elif step in MULTI:
        f.pop(MULTI[step][0], None)
    elif step == "salary":
        f.pop("salary_min", None)
        f["currency"], f["show_no_salary"] = "USD", True
    elif step == "age":
        f.pop("max_age_hours", None)
        f.pop("since_date", None)
    elif step == "frequency":
        draft["interval_min"], draft["schedule_times"] = 60, None
    elif step == "delivery":
        draft["delivery_mode"] = "batch"
    elif step == "quiet":
        draft["quiet_from"] = draft["quiet_to"] = draft["quiet_mode"] = None


def _toggle(values: list, value: str) -> list:
    return [v for v in values if v != value] if value in values else [*values, value]


# --- Команды ---------------------------------------------------------------

@router.message(Command("new"))
async def cmd_new(message: Message, state: FSMContext, app_config: AppConfig) -> None:
    await start_wizard(message, state, app_config)


@router.message(Wizard.active, F.text & ~F.text.startswith("/"))
async def on_text(message: Message, state: FSMContext, app_config: AppConfig) -> None:
    data = await state.get_data()
    step, draft = data["step"], data["draft"]
    f = draft["filters"]
    text = message.text.strip()
    error = None
    stay = False  # остаться на шаге (можно донастроить кнопками)

    if step == "name":
        if len(text) > MAX_NAME:
            error = f"Слишком длинно, до {MAX_NAME} символов."
        else:
            draft["name"] = text
    elif step in ("keywords", "exclude"):
        words = parse_keywords(text)
        if words:
            f[step] = words
        else:
            error = "Не нашёл ни одного слова. Напишите через запятую."
    elif step == "locations":
        added = parse_keywords(text)
        if not added:
            error = "Напишите города или страны через запятую."
        else:
            f["locations"] = list(dict.fromkeys([*(f.get("locations") or []), *added]))
            stay = True
    elif step == "salary":
        parsed = parse_salary(text)
        if parsed is None:
            error = "Не понял сумму. Пример: 2500 или 200000 руб."
        else:
            f["salary_min"] = parsed[0]
            if parsed[1]:
                f["currency"] = parsed[1]
            stay = True
    elif step == "age":
        parsed = parse_date(text)
        if parsed is None:
            error = "Дата — в формате ДД.ММ.ГГГГ, например 01.11.2026."
        elif parsed > date.today():
            error = "Дата в будущем."
        else:
            f["since_date"] = parsed.isoformat()
            f.pop("max_age_hours", None)
    elif step == "frequency":
        times = parse_times(text)
        if times is None:
            error = "Время — в формате ЧЧ:ММ через запятую, например 09:00, 18:00."
        else:
            draft["schedule_times"] = times
    elif step == "quiet":
        parsed = parse_interval(text)
        if parsed is None:
            error = "Интервал — в формате ЧЧ:ММ-ЧЧ:ММ, например 23:00-08:00."
        else:
            draft["quiet_from"], draft["quiet_to"] = parsed
            draft["quiet_mode"] = draft.get("quiet_mode") or "defer"
            stay = True
    else:
        error = "На этом шаге выберите вариант кнопками."

    if error:
        await message.answer(error)
        return
    await state.update_data(draft=draft)
    if not stay:
        await _next(state)
    await show_current(message, state, app_config, edit=False)


@router.callback_query(F.data.startswith("wz:"))
async def on_callback(
    query: CallbackQuery, state: FSMContext, app_config: AppConfig,
    sessionmaker: async_sessionmaker, runtime=None,
) -> None:
    if await state.get_state() != Wizard.active.state:
        await query.answer("Мастер уже закрыт. Новый профиль — /new", show_alert=True)
        return
    _, step, action, *rest = query.data.split(":", 3)
    arg = rest[0] if rest else None
    data = await state.get_data()
    if step != data["step"] and not (step == SUMMARY and data["step"] == SUMMARY):
        await query.answer("Этот шаг уже пройден")
        return
    draft = data["draft"]
    f = draft["filters"]

    if action == "cancel":
        await state.clear()
        await query.message.edit_text("Создание профиля отменено." if not data.get("profile_id")
                                      else "Изменения не сохранены.")
        await query.answer()
        return
    if action == "back":
        await _back(state)
    elif action == "skip":
        _skip(step, draft)
        await state.update_data(draft=draft)
        await _next(state)
    elif action == "done":
        await _next(state)
    elif step == SUMMARY:
        await _summary_action(query, state, app_config, sessionmaker, runtime, action, arg)
        return
    elif action == "t":  # переключатель в мультиселекте
        key = MULTI[step][0] if step in MULTI else step
        f[key] = [] if arg == "any" else _toggle(f.get(key) or [], arg)
        await state.update_data(draft=draft)
    elif action == "s":  # одиночный выбор
        if step == "keywords":
            f["search_in"] = arg
        elif step == "salary":
            f["currency"] = arg
        elif step == "age":
            f["max_age_hours"] = int(arg)
            f.pop("since_date", None)
            await state.update_data(draft=draft)
            await _next(state)
        elif step == "frequency":
            draft["interval_min"], draft["schedule_times"] = int(arg), None
            await state.update_data(draft=draft)
            await _next(state)
        elif step == "delivery":
            draft["delivery_mode"] = arg
            await state.update_data(draft=draft)
            await _next(state)
        elif step == "quiet":
            draft["quiet_mode"] = arg
        await state.update_data(draft=draft)
    elif action == "nosal":
        f["show_no_salary"] = not f.get("show_no_salary", True)
        await state.update_data(draft=draft)
    elif action == "off":
        _skip("quiet", draft)
        await state.update_data(draft=draft)
    await show_current(query, state, app_config, edit=True)
    await query.answer()


async def _summary_action(query: CallbackQuery, state: FSMContext, app_config: AppConfig,
                          sessionmaker: async_sessionmaker, runtime, action: str,
                          arg: str | None) -> None:
    data = await state.get_data()
    draft = data["draft"]

    if action == "strict":
        draft["strict_unknown"] = not draft.get("strict_unknown")
        await state.update_data(draft=draft)
    elif action == "single":
        draft["delivery_mode"] = "single"
        await state.update_data(draft=draft)
    elif action == "menu":
        text, markup = render_menu()
        await query.message.edit_text(text, reply_markup=markup)
        await query.answer()
        return
    elif action == "goto":
        await state.update_data(step=arg, jump=True)
    elif action == "trial":
        await query.answer("Ищу…")
        await _trial(query, state, app_config, sessionmaker, runtime)
        return
    elif action == "save":
        await _save(query, state, app_config, sessionmaker, runtime)
        return
    await show_current(query, state, app_config, edit=True)
    await query.answer()


async def _trial(query: CallbackQuery, state: FSMContext, app_config: AppConfig,
                 sessionmaker: async_sessionmaker, runtime) -> None:
    data = await state.get_data()
    draft = data["draft"]
    if runtime is not None:
        await query.message.edit_text(query.message.html_text + "\n\n⏳ Собираю вакансии…")
        await runtime.ensure_collected()
    async with sessionmaker() as session:
        user = await get_or_create_user(session, query.from_user.id,
                                        app_config.defaults.timezone)
        result = await trial_search(session, user, draft)
        ids = [v.id for v, _ in result.examples]
        links: dict[int, list[VacancyLink]] = {}
        for link in (await session.execute(
                select(VacancyLink).where(VacancyLink.vacancy_id.in_(ids)).order_by(VacancyLink.id)
        )).scalars():
            links.setdefault(link.vacancy_id, []).append(link)
        tz = ZoneInfo(user.timezone)
        await session.commit()
    extra = f"🔍 <b>Пробный поиск:</b> за последние 24 ч подошло бы <b>{result.total}</b>."
    if result.examples:
        cards = render_cards(result.examples, links, app_config, tz,
                             draft["filters"].get("currency") or "USD")
        extra += "\nПримеры:\n\n" + "\n\n".join(card for _, card in cards)
    suggest = result.total <= 10 and draft.get("delivery_mode") != "single"
    if suggest:
        extra += "\n\n💡 Совпадений немного — подойдёт режим «поштучно»."
    await show_current(query, state, app_config, edit=True, extra=extra, suggest_single=suggest)


async def _save(query: CallbackQuery, state: FSMContext, app_config: AppConfig,
                sessionmaker: async_sessionmaker, runtime) -> None:
    data = await state.get_data()
    draft = data["draft"]
    profile_id = data.get("profile_id")
    async with sessionmaker() as session:
        user = await get_or_create_user(session, query.from_user.id,
                                        app_config.defaults.timezone)
        if not draft.get("name"):
            count = await session.scalar(
                select(func.count()).select_from(Profile).where(Profile.user_id == user.id))
            draft["name"] = f"Профиль {count + 1}"
        same_name = select(Profile.id).where(
            Profile.user_id == user.id, Profile.name == draft["name"])
        if profile_id:
            same_name = same_name.where(Profile.id != profile_id)
        clash = await session.scalar(same_name)
        if clash:
            await query.answer("Профиль с таким названием уже есть — измените название",
                               show_alert=True)
            return
        if profile_id:
            profile = await session.get(Profile, profile_id)
            if profile is None or profile.user_id != user.id:
                await state.clear()
                await query.message.edit_text("Профиль не найден.")
                await query.answer()
                return
        else:
            profile = Profile(user_id=user.id)
            session.add(profile)
        apply_draft(profile, draft)
        profile.enabled = True
        profile.managed_by_config = False  # изменён в чате — config.yaml его не перезаписывает
        await session.commit()
        saved_id = profile.id
    await state.clear()
    if runtime is not None:
        await runtime.reschedule()
        if not profile_id:
            await runtime.deliver_soon(saved_id)
    verb = "сохранён" if profile_id else "сохранён и включён"
    await query.message.edit_text(
        f"✅ Профиль <b>{escape(draft['name'])}</b> {verb}.\n"
        + ("Первая подборка придёт в ближайшие минуты.\n" if not profile_id else "")
        + "Управление профилями — /profiles"
    )
    await query.answer()
