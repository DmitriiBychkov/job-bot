"""Зарплата из текста: «от 80 000 до 130 000 ₽», «$100k - $120k», «€50,000/year», «3000-4000 GEL».

Используется и для постов Telegram-каналов.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from jobbot.pipeline.text import fold

_CURRENCY_TOKENS = (
    (r"\$|usd|долл\w*|dollars?", "USD"),
    (r"€|eur|euro?s?|евро", "EUR"),
    (r"₽|руб\w*|rub|rur|р\.", "RUB"),
    (r"₾|gel|лари|ლარი", "GEL"),
)
_CURRENCY_RE = [(re.compile(rf"(?<![a-zа-я]){p}(?![a-zа-я])"), code) for p, code in _CURRENCY_TOKENS]
_NUMBER = r"\d[\d\s  .,]*\d|\d"
_AMOUNT_RE = re.compile(rf"({_NUMBER})\s*(k|к|тыс\.?|thousand)?(?![\w])(?!\s*%)")
# Между границами вилки — только тире/«до» и, возможно, валюта: «$100k - $120k», «80 000 руб. – 90 000»
_RANGE_SEP_RE = re.compile(
    r"\s*(?:[$€₽₾]|руб\.?|р\.|usd|eur|gel)?\s*(?:-|–|—|до|to)\s*(?:[$€₽₾]|usd|eur|gel)?\s*"
)
_PERIODS = (
    (re.compile(r"/\s*(?:h|hr|hour)|per hour|hourly|в час|/час|почасов"), "hour"),
    (re.compile(r"/\s*(?:y|yr|year)|per year|annual\w*|yearly|в год|/год|годов"), "year"),
    (re.compile(r"/\s*(?:mo|month)|per month|monthly|в месяц|/мес|месяч"), "month"),
)
_FROM_RE = re.compile(r"(?<!\w)(?:от|from|starting at)\s*$")
_TO_RE = re.compile(r"(?<!\w)(?:до|up to|to)\s*$")


@dataclass(slots=True)
class Salary:
    salary_from: float | None
    salary_to: float | None
    currency: str | None
    period: str | None


def _to_number(raw: str, suffix: str | None) -> float | None:
    s = raw.replace(" ", "").replace(" ", "").replace(" ", "")
    # «50,000» / «50.000» — разделители тысяч; «4.5k» — дробь
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", s):
        s = re.sub(r"[.,]", "", s)
    else:
        s = s.replace(",", ".")
        if s.count(".") > 1:
            return None
    try:
        value = float(s)
    except ValueError:
        return None
    if suffix:
        value *= 1000
    return value


def detect_currency(text: str) -> str | None:
    t = fold(text)
    for rx, code in _CURRENCY_RE:
        if rx.search(t):
            return code
    return None


def parse_salary_text(text: str | None, min_amount: float = 100) -> Salary | None:
    """None — если в тексте нет похожей на зарплату суммы."""
    if not text:
        return None
    t = fold(text)
    period = next((p for rx, p in _PERIODS if rx.search(t)), None)
    threshold = 5 if period == "hour" else min_amount  # «$40/hour» — тоже зарплата
    found: list[tuple[float, int, int, bool]] = []
    for m in _AMOUNT_RE.finditer(t):
        value = _to_number(m.group(1), m.group(2))
        if value is not None:
            found.append((value, m.start(), m.end(), bool(m.group(2))))
    for i in range(len(found) - 1):  # «150–200 тыс.», «$3–4k»: множитель стоит один раз в конце
        (a, s1, e1, k1), (b, s2, _, k2) = found[i], found[i + 1]
        if k2 and not k1 and re.fullmatch(r"\s*(?:-|–|—|до|to)\s*", t[e1:s2]) and a * 1000 <= b * 1.5:
            found[i] = (a * 1000, s1, e1, True)
    amounts = [(v, s, e) for v, s, e, _ in found if v >= threshold]
    if not amounts:
        return None
    currency = detect_currency(t)

    first = amounts[0]
    if len(amounts) >= 2:
        between = t[first[2]:amounts[1][1]]
        if len(between) <= 12 and _RANGE_SEP_RE.fullmatch(between):
            lo, hi = sorted((first[0], amounts[1][0]))
            return Salary(lo, hi, currency, period)
    before = t[max(0, first[1] - 15):first[1]]
    if _TO_RE.search(before):
        return Salary(None, first[0], currency, period)
    return Salary(first[0], None, currency, period)


def infer_period(salary: Salary) -> str:
    """Период, если он не указан: для USD/EUR суммы от 20 000 — явно годовые, иначе месяц."""
    if salary.period:
        return salary.period
    top = max(v for v in (salary.salary_from, salary.salary_to) if v is not None)
    if salary.currency in ("USD", "EUR") and top >= 20000:
        return "year"
    return "month"
