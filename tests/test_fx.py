from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import respx

from jobbot.db.models import FxRate, utcnow
from jobbot.pipeline.fx import (
    CBR_URL,
    convert,
    load_rates,
    monthly_in,
    parse_cbr,
    refresh_rates,
    to_monthly,
)
from jobbot.sources.http import HttpFetcher

FIXTURE = Path(__file__).parent / "fixtures" / "cbr_daily.xml"
RATES = {"USD": 1.0, "RUB": 1 / 80, "EUR": 1.1, "GEL": 0.37}


def test_parse_cbr_fixture():
    rates = parse_cbr(FIXTURE.read_bytes())
    assert set(rates) == {"USD", "EUR", "RUB", "GEL"}
    assert rates["USD"] == 1.0
    assert rates["EUR"] == pytest.approx(90.2948 / 82.2732)
    assert rates["RUB"] == pytest.approx(1 / 82.2732)
    assert rates["GEL"] == pytest.approx(31.7449 / 82.2732)


def test_parse_cbr_nominal():
    xml = ('<?xml version="1.0" encoding="windows-1251"?><ValCurs>'
           '<Valute><CharCode>USD</CharCode><Nominal>1</Nominal><Value>80,0</Value></Valute>'
           '<Valute><CharCode>GEL</CharCode><Nominal>10</Nominal><Value>300,0</Value></Valute>'
           '</ValCurs>').encode("cp1251")
    assert parse_cbr(xml)["GEL"] == pytest.approx(30 / 80)


def test_parse_cbr_without_usd():
    with pytest.raises(ValueError):
        parse_cbr(b"<ValCurs></ValCurs>")


def test_to_monthly():
    assert to_monthly(20, "hour") == 3200
    assert to_monthly(120000, "year") == 10000
    assert to_monthly(5000, "month") == 5000
    assert to_monthly(5000, None) == 5000


def test_convert():
    assert convert(100, "USD", "USD", {}) == 100
    assert convert(200000, "RUB", "USD", RATES) == pytest.approx(2500)
    assert convert(1000, "USD", "GEL", RATES) == pytest.approx(1000 / 0.37)
    assert convert(1, "JPY", "USD", RATES) is None


def test_monthly_in():
    assert monthly_in(120000, "USD", "year", "USD", RATES) == 10000
    assert monthly_in(None, "USD", None, "USD", RATES) is None
    assert monthly_in(100, None, None, "USD", RATES) is None


@respx.mock
async def test_refresh_rates_stores_and_caches(sessionmaker):
    route = respx.get(CBR_URL).mock(return_value=httpx.Response(200, content=FIXTURE.read_bytes()))
    async with httpx.AsyncClient() as client:
        http = HttpFetcher(client, 0, retry_delays=())
        assert await refresh_rates(http, sessionmaker) is True
        assert await refresh_rates(http, sessionmaker) is False  # кэш свежий
        assert route.call_count == 1
    async with sessionmaker() as s:
        rates = await load_rates(s)
    assert rates["GEL"] == pytest.approx(31.7449 / 82.2732)


@respx.mock
async def test_refresh_rates_after_24h_and_on_error(sessionmaker):
    async with sessionmaker() as s:
        s.add(FxRate(currency="USD", rate_to_usd=1.0, updated_at=utcnow() - timedelta(hours=25)))
        await s.commit()
    respx.get(CBR_URL).mock(return_value=httpx.Response(500))
    async with httpx.AsyncClient() as client:
        assert await refresh_rates(HttpFetcher(client, 0, retry_delays=()), sessionmaker) is False
    async with sessionmaker() as s:
        assert await load_rates(s) == {"USD": 1.0}  # старый кэш остался
