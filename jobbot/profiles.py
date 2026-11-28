"""Профиль поиска: варианты фильтров, черновик мастера, сводка, пробный поиск."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from html import escape

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jobbot.config import INTERVALS_MIN, AppConfig
from jobbot.db.models import Delivery, HiddenCompany, Profile, User, Vacancy, VacancyLink, utcnow
from jobbot.pipeline.filters import FilterContext, MatchResult, evaluate
from jobbot.pipeline.fx import CURRENCIES, CURRENCY_ALIASES, load_rates

GRADE_LABELS = {
    "intern": "Стажёр", "junior": "Junior", "middle": "Middle", "senior": "Senior",
    "lead": "Lead", "head": "Руководитель",
}
GRADE_HINT = "Junior — до 1 года опыта, Middle — 1–3 года, Senior — 3–6 лет, Lead — 6+ лет."
FORMAT_LABELS = {"remote": "Удалёнка", "office": "Офис", "hybrid": "Гибрид"}
LANGUAGE_LABELS = {"ru": "Русский", "en": "Английский", "ka": "Грузинский"}
LANGUAGE_SHORT = {"ru": "RU", "en": "EN", "ka": "KA"}
EMPLOYMENT_LABELS = {
    "full": "Полная", "part": "Частичная", "project": "Проектная, фриланс",
    "internship": "Стажировка", "shift": "Вахта",
}
AGE_OPTIONS = {1: "1 ч", 6: "6 ч", 24: "24 ч", 72: "3 дня", 168: "7 дней"}
INTERVAL_LABELS = {15: "15 мин", 30: "30 мин", 60: "1 ч", 180: "3 ч", 360: "6 ч", 720: "12 ч",
                   1440: "24 ч"}
QUICK_LOCATIONS = ("Батуми", "Тбилиси", "Грузия", "Россия")
DELIVERY_LABELS = {"batch": "Пачка", "single": "Поштучно"}
QUIET_MODE_LABELS = {"defer": "Отложить", "silent": "Без звука"}
DEFAULT_INTERVAL = 60
TRIAL_HOURS = 24
TRIAL_EXAMPLES = 3

assert set(INTERVAL_LABELS) == set(INTERVALS_MIN)


def empty_draft() -> dict:
    return {
        "name": None,
        "filters": {"search_in": "all", "currency": "USD", "show_no_salary": True},
        "interval_min": DEFAULT_INTERVAL,
        "schedule_times": None,
        "delivery_mode": "batch",
        "quiet_from": None,
        "quiet_to": None,
        "quiet_mode": None,
        "strict_unknown": False,
    }


def _fmt_time(t: time | None) -> str | None:
    return t.strftime("%H:%M") if t else None


def draft_from_profile(profile: Profile) -> dict:
    draft = empty_draft()
    draft.update(
        name=profile.name,
        filters={**draft["filters"], **copy.deepcopy(profile.filters or {})},
        interval_min=profile.interval_min,
        schedule_times=list(profile.schedule_times) if profile.schedule_times else None,
        delivery_mode=profile.delivery_mode,
        quiet_from=_fmt_time(profile.quiet_from),
        quiet_to=_fmt_time(profile.quiet_to),
        quiet_mode=profile.quiet_mode,
        strict_unknown=profile.strict_unknown,
    )
    return draft


def _parse_time(value: str | None) -> time | None:
    return time.fromisoformat(value) if value else None


def clean_filters(filters: dict) -> dict:
    """Убирает пустые значения, чтобы JSON профиля был читаемым."""
    result = {}
    for key, value in filters.items():
        if value in (None, "", [], {}):
            continue
        result[key] = value
    result.setdefault("search_in", "all")
    result.setdefault("currency", "USD")
    result.setdefault("show_no_salary", True)
    return result


def apply_draft(profile: Profile, draft: dict) -> None:
    profile.name = draft["name"]
    profile.filters = clean_filters(draft["filters"])
    profile.interval_min = draft.get("interval_min") or DEFAULT_INTERVAL
    profile.schedule_times = draft.get("schedule_times") or None
    profile.delivery_mode = draft.get("delivery_mode") or "batch"
    profile.quiet_from = _parse_time(draft.get("quiet_from"))
    profile.quiet_to = _parse_time(draft.get("quiet_to"))
    profile.quiet_mode = draft.get("quiet_mode") if profile.quiet_from else None
    profile.strict_unknown = bool(draft.get("strict_unknown"))


# --- Разбор ввода ----------------------------------------------------------

def parse_salary(text: str) -> tuple[float, str | None] | None:
    """«2500», «2 500 usd», «200000 руб» → (сумма, валюта|None)."""
    raw = text.strip().upper().replace(" ", " ")
    currency = None
    for alias, code in sorted(CURRENCY_ALIASES.items(), key=lambda kv: -len(kv[0])):
        if alias in raw:
            currency = code
            raw = raw.replace(alias, " ")
            break
    digits = raw.replace(" ", "").replace(",", ".")
    if digits.endswith("K") or digits.endswith("К"):
        digits, mult = digits[:-1], 1000
    else:
        mult = 1
    try:
        amount = float(digits) * mult
    except ValueError:
        return None
    return (amount, currency) if amount > 0 else None


def parse_date(text: str) -> date | None:
    try:
        return datetime.strptime(text.strip(), "%d.%m.%Y").date()
    except ValueError:
        return None


_TIME_RE = re.compile(r"^(\d{1,2})(?:[:.](\d{2}))?$")


def parse_times(text: str) -> list[str] | None:
    """«9:00, 18:00» → ["09:00", "18:00"]; None — если что-то не время."""
    result = []
    for part in text.replace(";", ",").replace(" ", ",").split(","):
        part = part.strip()
        if not part:
            continue
        m = _TIME_RE.match(part)
        if not m:
            return None
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        if hour > 23 or minute > 59:
            return None
        result.append(f"{hour:02d}:{minute:02d}")
    return sorted(set(result)) or None


def parse_interval(text: str) -> tuple[str, str] | None:
    """«23:00-08:00» → ("23:00", "08:00")."""
    parts = text.replace("—", "-").replace("–", "-").split("-")
    if len(parts) != 2:
        return None
    times = [parse_times(p) for p in parts]
    if not all(times) or len(times[0]) != 1 or len(times[1]) != 1:
        return None
    if times[0][0] == times[1][0]:
        return None
    return times[0][0], times[1][0]


# --- Сводка ----------------------------------------------------------------

def _labels(values: list[str] | None, labels: dict) -> str:
    return ", ".join(labels.get(v, v) for v in values) if values else "не важно"


def frequency_text(draft: dict) -> str:
    if draft.get("schedule_times"):
        return "в " + ", ".join(draft["schedule_times"])
    return "каждые " + INTERVAL_LABELS.get(draft.get("interval_min") or DEFAULT_INTERVAL, "?")


def age_text(filters: dict) -> str:
    if filters.get("since_date"):
        return "с " + date.fromisoformat(filters["since_date"]).strftime("%d.%m.%Y")
    if filters.get("max_age_hours"):
        return "за " + AGE_OPTIONS.get(filters["max_age_hours"], f"{filters['max_age_hours']} ч")
    return "не важно"


def salary_text(filters: dict) -> str:
    currency = filters.get("currency") or "USD"
    base = (f"от {filters['salary_min']:,.0f} {currency}/мес".replace(",", " ")
            if filters.get("salary_min") else "не важно")
    no_salary = "показывать" if filters.get("show_no_salary", True) else "скрывать"
    return f"{base}; без указанной зарплаты — {no_salary}"


def quiet_text(draft: dict) -> str:
    if not draft.get("quiet_from"):
        return "выкл"
    mode = QUIET_MODE_LABELS.get(draft.get("quiet_mode") or "defer", "")
    return f"{draft['quiet_from']}–{draft['quiet_to']}, {mode.lower()}"


def sources_text(filters: dict, app_config: AppConfig) -> str:
    selected = filters.get("sources")
    if not selected:
        return "все включённые"
    return ", ".join((app_config.sources[s].title or s) if s in app_config.sources else s
                     for s in selected)


def summary_text(draft: dict, app_config: AppConfig) -> str:
    f = draft["filters"]
    where = "только в названии" if f.get("search_in") == "title" else "в названии и описании"
    rows = [
        ("Ключевые слова", (", ".join(f.get("keywords") or []) or "любые") + f" ({where})"),
        ("Исключения", ", ".join(f.get("exclude") or []) or "нет"),
        ("Грейд", _labels(f.get("grades"), GRADE_LABELS)),
        ("Формат", _labels(f.get("formats"), FORMAT_LABELS)),
        ("Локация", ", ".join(f.get("locations") or []) or "любая"),
        ("Зарплата", salary_text(f)),
        ("Язык", _labels(f.get("languages"), LANGUAGE_LABELS)),
        ("Занятость", _labels(f.get("employment"), EMPLOYMENT_LABELS)),
        ("Давность", age_text(f)),
        ("Источники", sources_text(f, app_config)),
        ("Частота", frequency_text(draft)),
        ("Доставка", DELIVERY_LABELS.get(draft.get("delivery_mode"), "Пачка")),
        ("Тихий режим", quiet_text(draft)),
        ("Строгий режим", "вкл — неизвестное поле = не подходит" if draft.get("strict_unknown")
         else "выкл — неизвестные поля пропускаются с пометкой"),
    ]
    lines = [f"<b>{escape(draft.get('name') or 'Без названия')}</b>"]
    lines += [f"• {name}: {escape(str(value))}" for name, value in rows]
    return "\n".join(lines)


# --- Фильтрация в БД -------------------------------------------------------

async def filter_context(session: AsyncSession, user: User, now: datetime | None = None
                         ) -> FilterContext:
    hidden = set((await session.execute(
        select(HiddenCompany.company_normalized).where(HiddenCompany.user_id == user.id)
    )).scalars())
    hidden_fps = set((await session.execute(
        select(Vacancy.fingerprint).join(Delivery, Delivery.vacancy_id == Vacancy.id)
        .join(Profile, Profile.id == Delivery.profile_id)
        .where(Profile.user_id == user.id, Delivery.status == "hidden")
    )).scalars())
    return FilterContext(rates=await load_rates(session), hidden_companies=hidden,
                         hidden_fingerprints=hidden_fps, now=now or utcnow(), tz=user.timezone)


async def link_sources(session: AsyncSession, vacancy_ids: list[int]) -> dict[int, set[str]]:
    result: dict[int, set[str]] = {}
    if not vacancy_ids:
        return result
    rows = await session.execute(
        select(VacancyLink.vacancy_id, VacancyLink.source).where(
            VacancyLink.vacancy_id.in_(vacancy_ids))
    )
    for vid, source in rows.all():
        result.setdefault(vid, set()).add(source)
    return result


@dataclass(slots=True)
class TrialResult:
    total: int
    examples: list[tuple[Vacancy, MatchResult]]


async def trial_search(
    session: AsyncSession, user: User, draft: dict, now: datetime | None = None
) -> TrialResult:
    """Сколько вакансий за последние 24 ч подошло бы под черновик + 3 примера."""
    now = now or utcnow()
    since = now - timedelta(hours=TRIAL_HOURS)
    published = func.coalesce(Vacancy.published_at, Vacancy.first_seen_at)
    vacancies = list((await session.execute(
        select(Vacancy).where(published >= since).order_by(published.desc())
    )).scalars())
    ctx = await filter_context(session, user, now)
    sources = await link_sources(session, [v.id for v in vacancies])
    matched = []
    for v in vacancies:
        result = evaluate(draft["filters"], v, sources.get(v.id, set()), ctx,
                          strict=bool(draft.get("strict_unknown")))
        if result.ok:
            matched.append((v, result))
    return TrialResult(len(matched), matched[:TRIAL_EXAMPLES])
