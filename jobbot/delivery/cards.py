"""Карточки (раздел 5): компактные для пачки (две строки) и полные для поштучной доставки.
Неизвестные поля не выводятся — без «n/a»."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from jobbot.db.models import Vacancy

MAX_MESSAGE_LEN = 4096
BATCH_SIZE = 10
MAX_TITLE_LEN = 150

_PERIOD = {"hour": "/час", "month": "/мес", "year": "/год"}
_FORMAT = {"remote": "Удалёнка", "office": "Офис", "hybrid": "Гибрид"}


@dataclass(slots=True)
class CardLink:
    source_title: str
    url: str


def _num(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ")


def format_salary(v: Vacancy) -> str | None:
    if v.salary_from is None and v.salary_to is None:
        return None
    if v.salary_from is not None and v.salary_to is not None and v.salary_from != v.salary_to:
        amount = f"{_num(v.salary_from)}–{_num(v.salary_to)}"
    elif v.salary_from is not None:
        amount = (
            _num(v.salary_from) if v.salary_to is not None else f"от {_num(v.salary_from)}"
        )
    else:
        amount = f"до {_num(v.salary_to)}"
    currency = f" {v.currency}" if v.currency else ""
    return f"{amount}{currency}{_PERIOD.get(v.salary_period or '', '')}"


def format_date(dt: datetime, tz: ZoneInfo) -> str:
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).strftime("%d.%m.%Y %H:%M")


GRADE_SHORT = {
    "intern": "Стажёр", "junior": "Junior", "middle": "Middle", "senior": "Senior",
    "lead": "Lead", "head": "Руководитель",
}


def compact_card(
    num: int,
    v: Vacancy,
    links: list[CardLink],
    tz: ZoneInfo,
    profile_currency: str | None = None,
    converted: float | None = None,
    unknown: list[str] | None = None,
) -> str:
    """converted — верхняя граница зарплаты помесячно в валюте профиля (для «≈»)."""
    title = v.title if len(v.title) <= MAX_TITLE_LEN else v.title[: MAX_TITLE_LEN - 1] + "…"
    main_url = links[0].url if links else None
    head = f"<b>{escape(title)}</b>"
    if main_url:
        head = f'<a href="{escape(main_url, quote=True)}">{head}</a>'
    line1 = f"{num}. {head}"
    if v.company:
        line1 += f" — {escape(v.company)}"

    parts = []
    salary = _salary_text(v, profile_currency, converted)
    if salary:
        parts.append(f"💰 {salary}")
    if v.work_format in _FORMAT:
        parts.append(f"🌍 {_FORMAT[v.work_format]}")
    if v.location:
        parts.append(f"📍 {escape(v.location)}")
    if v.grade in GRADE_SHORT:
        parts.append(GRADE_SHORT[v.grade])
    parts.append(f"🗓 {format_date(v.published_at or v.first_seen_at, tz)}")
    if links:
        sources = ", ".join(
            f'<a href="{escape(link.url, quote=True)}">{escape(link.source_title)}</a>'
            for link in links
        )
        parts.append(f"источник: {sources}")
    if unknown:
        parts.append("❔ не указано: " + ", ".join(unknown))
    return f"{line1}\n" + " • ".join(parts)


def _plural_vacancies(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} новая вакансия"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} новые вакансии"
    return f"{n} новых вакансий"


def build_batch_messages(
    profile_name: str,
    cards: list[tuple[int, str]],
    header: str | None = None,
    note: str | None = None,
) -> list[tuple[str, list[int]]]:
    """cards: (vacancy_id, текст карточки с номером).

    Возвращает список (текст сообщения, id вакансий в нём): до 10 карточек
    и не больше 4096 символов на сообщение.
    """
    total = len(cards)
    header_base = header or f"🔎 <b>{escape(profile_name)}</b>: {_plural_vacancies(total)}"
    if note:
        header_base += f" · <i>{escape(note)}</i>"
    chunks: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    size = len(header_base) + 16  # запас под « (1/9)»
    for vid, card in cards:
        add = len(card) + 2
        if current and (len(current) >= BATCH_SIZE or size + add > MAX_MESSAGE_LEN):
            chunks.append(current)
            current, size = [], len(header_base) + 16
        current.append((vid, card))
        size += add
    if current:
        chunks.append(current)

    messages = []
    for i, chunk in enumerate(chunks, 1):
        header = header_base + (f" ({i}/{len(chunks)})" if len(chunks) > 1 else "")
        text = header + "\n\n" + "\n\n".join(card for _, card in chunk)
        messages.append((text, [vid for vid, _ in chunk]))
    return messages


_EMPLOYMENT = {"full": "Полная", "part": "Частичная", "project": "Проектная",
               "internship": "Стажировка", "shift": "Вахта"}
_LANGUAGE = {"ru": "RU", "en": "EN", "ka": "KA"}


def _salary_text(v: Vacancy, profile_currency: str | None, converted: float | None) -> str | None:
    salary = format_salary(v)
    if salary and converted is not None and profile_currency and v.currency != profile_currency:
        salary += f" (≈ {_num(converted)} {profile_currency}/мес)"
    return salary


def full_card(
    v: Vacancy,
    links: list[CardLink],
    tz: ZoneInfo,
    profile_currency: str | None = None,
    converted: float | None = None,
    unknown: list[str] | None = None,
    profile_name: str | None = None,
) -> str:
    """Карточка для поштучной доставки и «развернуть» из пачки (раздел 5)."""
    title = v.title if len(v.title) <= MAX_TITLE_LEN else v.title[: MAX_TITLE_LEN - 1] + "…"
    lines = [f"🔹 <b>{escape(title)}</b>" + (f" — {escape(v.company)}" if v.company else "")]
    row = []
    salary = _salary_text(v, profile_currency, converted)
    if salary:
        row.append(f"💰 {salary}")
    if v.work_format in _FORMAT:
        row.append(f"🌍 {_FORMAT[v.work_format]}")
    if v.employment in _EMPLOYMENT:
        row.append(f"⏱ {_EMPLOYMENT[v.employment]}")
    if row:
        lines.append(" • ".join(row))
    row = []
    if v.location:
        row.append(f"📍 {escape(v.location)}")
    if v.language in _LANGUAGE:
        row.append(f"🗣 {_LANGUAGE[v.language]}")
    if v.grade in GRADE_SHORT:
        row.append(GRADE_SHORT[v.grade])
    if row:
        lines.append(" • ".join(row))
    row = [f"🗓 опубликована {format_date(v.published_at or v.first_seen_at, tz)}"]
    if links:
        row.append("источник: " + ", ".join(
            f'<a href="{escape(link.url, quote=True)}">{escape(link.source_title)}</a>'
            for link in links))
    lines.append(" • ".join(row))
    if links:
        lines.append(f'🔗 <a href="{escape(links[0].url, quote=True)}">Открыть вакансию</a>')
    if unknown:
        lines.append("❔ не указано: " + ", ".join(unknown))
    if profile_name:
        lines.append(f"<i>{escape(profile_name)}</i>")
    return "\n".join(lines)


def hidden_line(v: Vacancy) -> str:
    """«Скрыть» сворачивает сообщение до одной строки."""
    title = v.title if len(v.title) <= 80 else v.title[:79] + "…"
    return f"🙈 <s>{escape(title)}</s>" + (f" — {escape(v.company)}" if v.company else "")
