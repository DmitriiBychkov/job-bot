import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from jobbot.sources.base import SourceQuery
from jobbot.sources.http import FetchError, HttpFetcher
from jobbot.sources.remoteok import API_URL, RemoteOkSource, parse_items

FIXTURE = Path(__file__).parent / "fixtures" / "remoteok_api.json"


def load_fixture() -> list:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def make_source(client: httpx.AsyncClient) -> RemoteOkSource:
    return RemoteOkSource(HttpFetcher(client, rate_limit_per_min=0, retry_delays=(0, 0, 0)))


def test_parse_skips_legal_notice():
    data = load_fixture()
    assert "legal" in data[0]
    items = parse_items(data)
    assert len(items) == len(data) - 1
    assert all(i.source == "remoteok" and i.work_format == "remote" for i in items)
    assert all(i.url.startswith("https://remoteOK.com/remote-jobs/") for i in items)


def test_parse_salary_and_fields():
    items = {i.external_id: i for i in parse_items(load_fixture())}
    with_salary = items["1138196"]
    assert with_salary.salary_from == 190000 and with_salary.salary_to == 249375
    assert with_salary.currency == "USD" and with_salary.salary_period == "year"
    assert with_salary.location == "US Only"
    assert with_salary.company == "Snowflake"
    assert with_salary.published_at == datetime(2026, 11, 26, 15, 20, 17)

    no_salary = items["1138198"]
    assert no_salary.salary_from is None and no_salary.currency is None


def test_parse_ignores_garbage():
    assert parse_items([{"legal": "x"}, {"id": 1}, "str", {"id": 2, "position": "QA"}]) == []


@respx.mock
async def test_fetch_filters_by_since():
    respx.get(API_URL).mock(return_value=httpx.Response(200, json=load_fixture()))
    async with httpx.AsyncClient() as client:
        items = await make_source(client).fetch(datetime(2026, 11, 26, 15, 10), SourceQuery())
    assert {i.external_id for i in items} == {"1138198", "1138196"}


@respx.mock
async def test_fetch_retries_on_500_then_fails():
    route = respx.get(API_URL).mock(return_value=httpx.Response(500))
    async with httpx.AsyncClient() as client:
        with pytest.raises(FetchError, match="HTTP 500"):
            await make_source(client).fetch(datetime(2026, 1, 1), SourceQuery())
    assert route.call_count == 4  # 1 попытка + 3 повтора


@respx.mock
async def test_fetch_recovers_after_retry():
    respx.get(API_URL).mock(side_effect=[
        httpx.Response(503), httpx.ConnectError("boom"), httpx.Response(200, json=load_fixture()),
    ])
    async with httpx.AsyncClient() as client:
        items = await make_source(client).fetch(datetime(2026, 1, 1), SourceQuery())
    assert len(items) == 7


@respx.mock
async def test_fetch_no_retry_on_403():
    route = respx.get(API_URL).mock(return_value=httpx.Response(403))
    async with httpx.AsyncClient() as client:
        with pytest.raises(FetchError, match="HTTP 403"):
            await make_source(client).fetch(datetime(2026, 1, 1), SourceQuery())
    assert route.call_count == 1
