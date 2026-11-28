"""Курсы валют: раз в сутки с ЦБ РФ (бесплатно), кэш в таблице fx_rates.

rate_to_usd — сколько USD в одной единице валюты.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from jobbot.db.models import FxRate, utcnow
from jobbot.sources.http import HttpFetcher

log = logging.getLogger(__name__)

CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
CURRENCIES = ("USD", "EUR", "RUB", "GEL")
REFRESH_EVERY = timedelta(hours=24)
HOURS_PER_MONTH = 160  # раздел 4: часовая × 160, годовая ÷ 12

# Обозначения валют в тексте и у источников
CURRENCY_ALIASES = {
    "USD": "USD", "$": "USD", "US$": "USD",
    "EUR": "EUR", "€": "EUR",
    "RUB": "RUB", "RUR": "RUB", "₽": "RUB", "РУБ": "RUB",
    "GEL": "GEL", "₾": "GEL", "ЛАРИ": "GEL",
}


def parse_cbr(content: bytes) -> dict[str, float]:
    """XML ЦБ → {валюта: rate_to_usd} для валют из CURRENCIES."""
    root = ET.fromstring(content)
    rub_per: dict[str, float] = {"RUB": 1.0}
    for valute in root.iter("Valute"):
        code = (valute.findtext("CharCode") or "").strip()
        if code not in CURRENCIES:
            continue
        nominal = float((valute.findtext("Nominal") or "1").replace(",", "."))
        value = float((valute.findtext("Value") or "0").replace(",", "."))
        if nominal > 0 and value > 0:
            rub_per[code] = value / nominal
    if "USD" not in rub_per:
        raise ValueError("В ответе ЦБ нет курса USD")
    usd = rub_per["USD"]
    return {code: rub / usd for code, rub in rub_per.items()}


async def load_rates(session: AsyncSession) -> dict[str, float]:
    rows = (await session.execute(select(FxRate))).scalars()
    rates = {r.currency: r.rate_to_usd for r in rows}
    rates.setdefault("USD", 1.0)
    return rates


async def refresh_rates(
    http: HttpFetcher, sessionmaker: async_sessionmaker, force: bool = False
) -> bool:
    """Обновляет курсы, если кэш старше суток. True — если обновили."""
    async with sessionmaker() as session:
        newest = await session.scalar(select(FxRate.updated_at).order_by(FxRate.updated_at.desc()))
    if not force and newest is not None and utcnow() - newest < REFRESH_EVERY:
        return False
    try:
        response = await http.get(CBR_URL)
        rates = parse_cbr(response.content)
    except Exception as exc:
        log.warning("Курсы ЦБ не обновлены: %s", exc)
        return False
    now = utcnow()
    async with sessionmaker() as session:
        for code, rate in rates.items():
            row = await session.get(FxRate, code) or FxRate(currency=code)
            row.rate_to_usd = rate
            row.updated_at = now
            session.add(row)
        await session.commit()
    log.info("Курсы ЦБ обновлены: %s", ", ".join(f"{k}={v:.5f}" for k, v in sorted(rates.items())))
    return True


def to_monthly(amount: float, period: str | None) -> float:
    if period == "hour":
        return amount * HOURS_PER_MONTH
    if period == "year":
        return amount / 12
    return amount  # month или не указано — считаем помесячной


def convert(amount: float, src: str, dst: str, rates: dict[str, float]) -> float | None:
    """None — если курса одной из валют нет."""
    if src == dst:
        return amount
    if src not in rates or dst not in rates or rates[dst] == 0:
        return None
    return amount * rates[src] / rates[dst]


def monthly_in(
    amount: float | None, currency: str | None, period: str | None, target: str,
    rates: dict[str, float],
) -> float | None:
    if amount is None or not currency:
        return None
    return convert(to_monthly(amount, period), currency, target, rates)
