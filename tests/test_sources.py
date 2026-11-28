"""Адаптеры этапа 4 на сохранённых ответах (фикстурах) + robots.txt + реестр."""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
from pydantic import SecretStr

from jobbot.pipeline.normalize import normalize
from jobbot.pipeline.salary_text import Salary, infer_period, parse_salary_text
from jobbot.sources import habr_career, hr_ge, remotive, superjob, weworkremotely
from jobbot.sources.base import SourceQuery
from jobbot.sources.http import FetchError, HttpFetcher
from jobbot.sources.registry import build_sources
from jobbot.sources.robots import RobotsChecker, RobotsDisallowed

FX = Path(__file__).parent / "fixtures"


def fetcher(client) -> HttpFetcher:
    return HttpFetcher(client, rate_limit_per_min=0, retry_delays=())


def text(name: str) -> str:
    return (FX / name).read_text(encoding="utf-8")


# --- зарплата из текста --------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("от 80 000 до 130 000 ₽", (80000, 130000, "RUB", None)),
    ("$100k - $120k", (100000, 120000, "USD", None)),
    ("€50,000/year", (50000, None, "EUR", "year")),
    ("3000-4000 GEL", (3000, 4000, "GEL", None)),
    ("до 150 000 руб.", (None, 150000, "RUB", None)),
    ("$3k–4k", (3000, 4000, "USD", None)),
    ("$40/hour", (40, None, "USD", "hour")),
    ("USD 90,000 - 110,000 per year", (90000, 110000, "USD", "year")),
    ("4.5k EUR", (4500, None, "EUR", None)),
])
def test_parse_salary_text(raw, expected):
    s = parse_salary_text(raw)
    assert (s.salary_from, s.salary_to, s.currency, s.period) == expected


@pytest.mark.parametrize("raw", [None, "", "Competitive", "Опыт от 3 лет"])
def test_parse_salary_text_none(raw):
    assert parse_salary_text(raw) is None


def test_infer_period():
    assert infer_period(Salary(100000, 120000, "USD", None)) == "year"
    assert infer_period(Salary(4000, 5000, "USD", None)) == "month"
    assert infer_period(Salary(200000, None, "RUB", None)) == "month"
    assert infer_period(Salary(40, None, "USD", "hour")) == "hour"


# --- Remotive ----------------------------------------------------------------

def test_remotive_parse():
    items = remotive.parse_jobs(json.loads(text("remotive_api.json")))
    assert len(items) == 4
    first = items[0]
    assert first.source == "remotive" and first.external_id == "2091212"
    assert first.url.startswith("https://remotive.com/remote-jobs/")
    assert first.company == "Creative Force" and first.work_format == "remote"
    assert first.employment == "full"
    assert first.location.startswith("Europe")
    assert first.published_at == datetime(2026, 11, 25, 11, 26, 35)


def test_remotive_salary_text():
    data = {"jobs": [{"id": 1, "url": "https://remotive.com/j/1", "title": "QA",
                      "salary": "$90k - $110k", "publication_date": "2026-11-27T10:00:00"}]}
    [v] = remotive.parse_jobs(data)
    assert (v.salary_from, v.salary_to, v.currency, v.salary_period) == (90000, 110000, "USD", "year")


@respx.mock
async def test_remotive_fetch_since():
    respx.get(remotive.API_URL).mock(return_value=httpx.Response(200, text=text("remotive_api.json")))
    async with httpx.AsyncClient() as client:
        items = await remotive.RemotiveSource(fetcher(client)).fetch(
            datetime(2026, 11, 25), SourceQuery())
    assert [v.external_id for v in items] == ["2091212"]


# --- We Work Remotely ----------------------------------------------------------

def test_wwr_split_title():
    assert weworkremotely.split_title("Acme: Senior QA") == ("Acme", "Senior QA")
    assert weworkremotely.split_title("Just a title") == (None, "Just a title")
    assert weworkremotely.split_title("Acme: QA: Lead") == ("Acme", "QA: Lead")


def test_wwr_parse():
    items = weworkremotely.parse_feed((FX / "wwr.rss").read_bytes())
    assert len(items) == 5
    v = items[0]
    assert (v.company, v.title, v.location) == ("ElevenLabs", "Commercial Counsel - India", "Asia Only")
    assert v.employment == "full" and v.work_format == "remote"
    assert v.published_at == datetime(2026, 11, 27, 21, 0, 41)
    n = normalize(v)
    assert n.description and "<" not in n.description


def test_wwr_region_blocks_georgia():
    from jobbot.pipeline.filters import remote_restriction_ok

    items = weworkremotely.parse_feed((FX / "wwr.rss").read_bytes())
    assert remote_restriction_ok(items[1].location, None, {"грузия"}) is False  # USA Only


# --- Хабр Карьера ---------------------------------------------------------------

@pytest.mark.parametrize("title,expected", [
    ("Требуется «QA-инженер» (Санкт-Петербург, от 80 000 до 130 000 ₽)",
     ("QA-инженер", "Санкт-Петербург", "от 80 000 до 130 000 ₽")),
    ("Требуется «Архитектор 1С» (от 260 000 до 300 000 ₽)",
     ("Архитектор 1С", None, "от 260 000 до 300 000 ₽")),
    ("Требуется «DevOps-инженер» (Москва)", ("DevOps-инженер", "Москва", None)),
    ("Требуется «Тестировщик»", ("Тестировщик", None, None)),
    ("Требуется «Senior Go «Core»» (Москва, до 400 000 ₽)",
     ("Senior Go «Core»", "Москва", "до 400 000 ₽")),
    ("Просто заголовок", ("Просто заголовок", None, None)),
])
def test_habr_parse_title(title, expected):
    assert habr_career.parse_title(title) == expected


def test_habr_parse_feed():
    items = habr_career.parse_feed((FX / "habr_career.rss").read_bytes())
    assert len(items) == 6
    v = items[0]
    assert v.title == "Архитектор 1С" and v.company == "Top Selection"
    assert (v.salary_from, v.salary_to, v.currency, v.salary_period) == (260000, 300000, "RUB", "month")
    assert v.work_format == "remote" and v.employment == "full"
    assert v.published_at == datetime(2026, 11, 27, 17, 27, 27)  # +0300 → UTC
    assert v.external_id == "1000167826"
    assert items[2].location == "Москва" and items[2].salary_from == 200000


def test_habr_apply_details():
    v = habr_career.parse_feed((FX / "habr_career.rss").read_bytes())[1]
    habr_career.apply_details(v, text("habr_career_vacancy.html"))
    assert "Навыки" in v.description
    assert (v.salary_from, v.salary_to, v.currency, v.salary_period) == (80000, 130000, "RUB", "month")
    assert v.employment == "full"


def test_habr_details_garbage_ignored():
    v = habr_career.parse_feed((FX / "habr_career.rss").read_bytes())[1]
    before = v.description
    habr_career.apply_details(v, '<script type="application/ld+json">{bad json</script>')
    assert v.description == before


@respx.mock
async def test_habr_fetch_pages_details_and_robots():
    respx.get("https://career.habr.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /users\n"))
    rss = respx.get(url__regex=r"https://career\.habr\.com/vacancies/rss.*").mock(
        side_effect=[httpx.Response(200, content=(FX / "habr_career.rss").read_bytes()),
                     httpx.Response(200, content=b"<rss><channel></channel></rss>")])
    cards = respx.get(url__regex=r"https://career\.habr\.com/vacancies/\d+$").mock(
        return_value=httpx.Response(200, text=text("habr_career_vacancy.html")))
    async with httpx.AsyncClient() as client:
        src = habr_career.HabrCareerSource(fetcher(client), RobotsChecker(client))
        items = await src.fetch(datetime(2026, 11, 27, 15, 28), SourceQuery())
    assert [v.external_id for v in items] == ["1000167826", "1000170579", "1000169207", "1000167825"]
    assert rss.call_count == 2 and cards.call_count == 4


@respx.mock
async def test_habr_robots_disallow_stops_fetch():
    respx.get("https://career.habr.com/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /vacancies\n"))
    rss = respx.get(url__regex=r".*/vacancies/rss.*").mock(return_value=httpx.Response(200))
    async with httpx.AsyncClient() as client:
        src = habr_career.HabrCareerSource(fetcher(client), RobotsChecker(client))
        with pytest.raises(RobotsDisallowed):
            await src.fetch(datetime(2026, 11, 27), SourceQuery())
    assert rss.call_count == 0


# --- SuperJob -----------------------------------------------------------------

def test_superjob_parse():
    items = superjob.parse_objects(json.loads(text("superjob_vacancies.json")))
    qa, warehouse = items
    assert qa.title == "Тестировщик ПО (QA Engineer)" and qa.company == "ООО «Ромашка»"
    assert (qa.salary_from, qa.salary_to, qa.currency, qa.salary_period) == (150000, 200000, "RUB", "month")
    assert (qa.work_format, qa.employment, qa.grade, qa.location) == ("remote", "full", "senior", "Москва")
    assert qa.published_at == datetime(2026, 11, 27, 12, 0)
    assert warehouse.salary_from is None and warehouse.currency is None
    assert (warehouse.work_format, warehouse.employment, warehouse.grade) == ("office", "shift", "junior")


@respx.mock
async def test_superjob_fetch_sends_key_and_keywords():
    route = respx.get(superjob.API_URL).mock(
        return_value=httpx.Response(200, text=text("superjob_vacancies.json")))
    async with httpx.AsyncClient() as client:
        src = superjob.SuperJobSource(fetcher(client), api_key="secret")
        items = await src.fetch(datetime(2026, 11, 26), SourceQuery(keywords=["qa", "тестировщик"]))
    assert len(items) == 2
    request = route.calls[0].request
    assert request.headers["X-Api-App-Id"] == "secret"
    params = dict(request.url.params)
    assert params["keywords[0][keys]"] == "qa тестировщик" and params["keywords[0][skwc]"] == "or"
    assert params["date_published_from"] == str(int(datetime(2026, 11, 26, tzinfo=UTC).timestamp()))


@respx.mock
async def test_superjob_bad_key_no_retry():
    route = respx.get(superjob.API_URL).mock(return_value=httpx.Response(403))
    async with httpx.AsyncClient() as client:
        with pytest.raises(FetchError):
            await superjob.SuperJobSource(HttpFetcher(client, 0), api_key="bad").fetch(
                datetime(2026, 11, 26), SourceQuery())
    assert route.call_count == 1


async def test_superjob_without_key():
    with pytest.raises(RuntimeError, match="SUPERJOB_API_KEY"):
        await superjob.SuperJobSource(None).fetch(datetime(2026, 11, 26), SourceQuery())


# --- hr.ge ----------------------------------------------------------------------

def test_hr_ge_parse_list():
    items = hr_ge.parse_list(text("hr_ge_search.html"))
    assert len(items) == 6
    v = items[0]
    assert v.url == "https://www.hr.ge/announcement/504577" and v.company == "Geo Green"
    assert v.location == "თბილისი, ბათუმი"
    assert v.published_at == datetime(2026, 11, 27, 10, 45, 46, 533000)  # Тбилиси UTC+4 → UTC


def test_hr_ge_location_matches_batumi_filter():
    from jobbot.pipeline.filters import location_ok

    v = hr_ge.parse_list(text("hr_ge_search.html"))[0]
    assert location_ok(["Батуми"], "office", v.location, None) is True


def test_hr_ge_details():
    v = hr_ge.parse_list(text("hr_ge_search.html"))[0]
    hr_ge.apply_details(v, text("hr_ge_announcement.html"))
    assert v.description and v.work_format == "office" and v.salary_from is None
    v2 = hr_ge.parse_list(text("hr_ge_search.html"))[1]
    hr_ge.apply_details(v2, text("hr_ge_announcement_salary.html"))
    assert (v2.salary_from, v2.salary_to, v2.currency, v2.salary_period) == (1600, 2000, "GEL", "month")
    assert normalize(v).language == "ka"


def test_hr_ge_layout_changed():
    with pytest.raises(ValueError, match="ng-state"):
        hr_ge.parse_list("<html>new layout</html>")


@respx.mock
async def test_hr_ge_fetch():
    respx.get("https://www.hr.ge/robots.txt").mock(return_value=httpx.Response(200, text="User-Agent: *\nAllow: /\n"))
    respx.get(hr_ge.LIST_URL).mock(return_value=httpx.Response(200, text=text("hr_ge_search.html")))
    details = respx.get(url__regex=r"https://www\.hr\.ge/announcement/\d+$").mock(
        return_value=httpx.Response(200, text=text("hr_ge_announcement_salary.html")))
    async with httpx.AsyncClient() as client:
        src = hr_ge.HrGeSource(fetcher(client), RobotsChecker(client))
        items = await src.fetch(datetime(2026, 11, 27), SourceQuery())
    assert [v.external_id for v in items] == ["504577", "504231"]  # свежие, новые первыми
    assert details.call_count == 2 and all(v.salary_from == 1600 for v in items)


# --- robots.txt -----------------------------------------------------------------

@respx.mock
async def test_robots_rules():
    respx.get("https://a.test/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n"))
    respx.get("https://b.test/robots.txt").mock(return_value=httpx.Response(404))
    c_route = respx.get("https://c.test/robots.txt").mock(return_value=httpx.Response(503))
    async with httpx.AsyncClient() as client:
        robots = RobotsChecker(client)
        await robots.ensure_allowed("https://a.test/jobs")
        with pytest.raises(RobotsDisallowed):
            await robots.ensure_allowed("https://a.test/private/1")
        await robots.ensure_allowed("https://b.test/anything")  # нет файла — можно
        with pytest.raises(FetchError):
            await robots.ensure_allowed("https://c.test/jobs")  # недоступен — не ходим
    assert c_route.call_count == 1


@respx.mock
async def test_robots_cached():
    route = respx.get("https://a.test/robots.txt").mock(return_value=httpx.Response(200, text=""))
    async with httpx.AsyncClient() as client:
        robots = RobotsChecker(client)
        for _ in range(3):
            await robots.ensure_allowed("https://a.test/x")
    assert route.call_count == 1


# --- реестр ---------------------------------------------------------------------

def test_registry_skips_with_reasons(app_config):
    sources, skipped = build_sources(app_config, client=None, settings=None)
    assert set(sources) == {"remoteok", "remotive", "weworkremotely", "habr_career", "hr_ge"}
    assert "telegram" not in sources and "telegram" not in skipped  # читается отдельно
    for name in ("jobs_ge", "superjob"):  # отложены в v2 — выключены в конфиге
        assert name not in sources and name not in skipped


def test_registry_superjob_without_key(app_config):
    app_config.sources["superjob"].enabled = True
    sources, skipped = build_sources(app_config, client=None, settings=None)
    assert "superjob" not in sources and "SUPERJOB_API_KEY" in skipped["superjob"]


def test_registry_superjob_with_key(app_config):
    app_config.sources["superjob"].enabled = True
    settings = SimpleNamespace(superjob_api_key=SecretStr("k"))
    sources, skipped = build_sources(app_config, client=None, settings=settings)
    assert sources["superjob"].api_key == "k" and "superjob" not in skipped
    assert sources["habr_career"].html and not sources["remotive"].html


def test_registry_jobs_ge_reason(app_config):
    app_config.sources["jobs_ge"].enabled = True
    _, skipped = build_sources(app_config, client=None)
    assert "410" in skipped["jobs_ge"]
